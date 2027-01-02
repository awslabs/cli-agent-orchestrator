"""Single FastAPI entry point for all HTTP routes."""

import array
import asyncio
import fcntl
import hashlib
import json
import logging
import os
import pty
import re
import signal
import sqlite3
import stat
import struct
import subprocess
import termios
import threading
import time
import uuid
import weakref
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Annotated,
    Any,
    AsyncIterator,
    Callable,
    Dict,
    List,
    Literal,
    Optional,
    Sequence,
    Tuple,
    TypedDict,
    TypeVar,
    cast,
)

import yaml
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.requests import HTTPConnection
from fastapi.responses import JSONResponse, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from cli_agent_orchestrator.backends import TerminalBackendError, TerminalNotFoundError
from cli_agent_orchestrator.backends.base import answer_wanted, only_looking
from cli_agent_orchestrator.backends.herdr_app_backend import HerdrAppBackend
from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.backends.registry import get_backend
from cli_agent_orchestrator.cli.commands.agent_plugin import UNTRUSTED_CONTENT_WARNING
from cli_agent_orchestrator.cli.commands.init import seed_default_skills
from cli_agent_orchestrator.clients.database import (
    TerminalRecordCorruptError,
    create_delegation_edge,
    create_inbox_message,
    find_any_edge,
    get_handoff_result,
    get_inbox_messages,
    get_launch_record,
    get_terminal_metadata,
    init_db,
    unreadable_terminal_row,
    upsert_handoff_result,
)
from cli_agent_orchestrator.constants import (
    ALLOWED_HOSTS,
    API_BASE_URL,
    CALLBACK_TERMINAL_ID_ENV,
    CAO_HOME_DIR,
    CORS_ORIGINS,
    DECISION_RESPONSE_HEADER,
    DEFAULT_PROVIDER,
    HANDOFF_RESULTS_ROUTE,
    INBOX_DELIVERY_OUTCOME_WAIT,
    INBOX_IMMEDIATE_DELIVERY_WAIT,
    INBOX_POLLING_INTERVAL,
    INBOX_RECONCILE_INTERVAL,
    INSTANCE_LABEL_ENV,
    MODEL_ID_MAX_LEN,
    MODEL_ID_RE,
    OTEL_SERVICE_NAME,
    SERVER_HOST,
    SERVER_PORT,
    SERVER_VERSION,
    TERMINAL_GROUP_ELEMENT_MAX_LEN,
    TERMINAL_GROUP_MAX_ELEMENTS,
    TERMINAL_METADATA_MAX_BYTES,
    TERMINALS_RUN_STEP_ROUTE,
    TRUSTED_FORWARDER_IPS,
    WORKFLOW_ENV_ALLOWLIST,
    WORKFLOW_ENV_VALUE_MAX_LEN,
    WS_ALLOWED_CLIENTS,
    add_local_cors_origins,
    is_http_origin_allowed,
    is_ws_origin_allowed,
)
from cli_agent_orchestrator.decisions.engine import (
    DelegationRequest,
    bind_launch,
    launch_note,
    prepare_launch,
)
from cli_agent_orchestrator.decisions.owner import DELEGATION, WORKFLOW_STEP, launch_owner
from cli_agent_orchestrator.decisions.policy import DecisionInputError
from cli_agent_orchestrator.decisions.targets import TargetKind, profile_source
from cli_agent_orchestrator.decisions.types import LaunchPlan, ProviderOptions
from cli_agent_orchestrator.ext_apps import mount_widget_static
from cli_agent_orchestrator.graph.models import GraphView
from cli_agent_orchestrator.graph.providers import GraphProvider, get_provider

# Import the sinks package for its import-time @register_sink side effects
# ("okf", "obsidian", "graphml"); get_sink resolves by name from the registry.
from cli_agent_orchestrator.graph.sinks import get_sink
from cli_agent_orchestrator.models.delegation import EdgeSource
from cli_agent_orchestrator.models.flow import Flow
from cli_agent_orchestrator.models.inbox import (
    DeliveryOutcome,
    MessageStatus,
    OrchestrationType,
)
from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.models.memory import (
    LenientMemoryKey,
    MemoryKey,
    MemoryScope,
    MemoryScopeId,
    MemoryType,
    recall_wire_dict,
)
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.models.terminal import (
    Terminal,
    TerminalId,
    TerminalInputBlockedReason,
    TerminalLimitError,
)
from cli_agent_orchestrator.models.workflow import RecoveryPolicy
from cli_agent_orchestrator.plugins import PluginRegistry
from cli_agent_orchestrator.providers.base import OutputExtractionError
from cli_agent_orchestrator.providers.kiro_capabilities import (
    KiroCapabilityError,
)
from cli_agent_orchestrator.providers.kiro_identity import KiroAgentIdentityError
from cli_agent_orchestrator.providers.kiro_v3_schema import KiroV3Refusal
from cli_agent_orchestrator.security.auth import (
    SCOPE_ADMIN,
    SCOPE_READ,
    SCOPE_WRITE,
    SCOPES_SUPPORTED,
    RunStepCaller,
    _extract_bearer,
    extract_scopes_from_token,
    get_authorization_servers,
    get_run_step_caller,
    get_run_step_scopes,
    is_auth_enabled,
    is_idp_configured,
    require_any_scope,
)
from cli_agent_orchestrator.services import (
    approval_gate,
    approval_provenance,
    approval_store,
    cleanup_service,
    delegation_callback_service,
    ephemeral_service,
    flow_service,
    keep_service,
    lineage_service,
    manifest_freeze,
    secret_gate,
    session_service,
    settings_service,
    terminal_service,
)
from cli_agent_orchestrator.services.agent_step import (
    StepExecutionError,
    resolve_effective_working_directory,
    run_agent_step,
)
from cli_agent_orchestrator.services.cleanup_service import (
    cleanup_expired_memories,
    cleanup_old_data,
)
from cli_agent_orchestrator.services.config_service import ConfigService
from cli_agent_orchestrator.services.done_checks import MAX_LEAVES
from cli_agent_orchestrator.services.ephemeral_service import EphemeralPolicyError
from cli_agent_orchestrator.services.event_bus import bus
from cli_agent_orchestrator.services.event_log_service import RING_CAPACITY
from cli_agent_orchestrator.services.event_primitives import KINDS as EVENT_KINDS
from cli_agent_orchestrator.services.fifo_reader import fifo_manager
from cli_agent_orchestrator.services.flow_service import (
    FlowDefinitionError,
    FlowFileMissingError,
    FlowFileOutsideHomeError,
    FlowNotFoundError,
)
from cli_agent_orchestrator.services.herdr_app_inbox_service import HerdrAppInboxService
from cli_agent_orchestrator.services.herdr_inbox_registry import set_herdr_inbox_service
from cli_agent_orchestrator.services.herdr_inbox_service import HerdrInboxService
from cli_agent_orchestrator.services.inbox_service import DeliveryHandOff, inbox_service
from cli_agent_orchestrator.services.install_service import (
    InstallResult,
    KiroAgentPathError,
    install_agent,
)
from cli_agent_orchestrator.services.log_writer import log_writer
from cli_agent_orchestrator.services.profile_search import (
    DEFAULT_LIMIT as PROFILE_SEARCH_DEFAULT_LIMIT,
)
from cli_agent_orchestrator.services.prompt_answer_service import (
    HermesNumberedAnswerUnavailableError,
    UnsupportedPromptAnswerError,
    dispatch_http_prompt_chip,
    prompt_chip_answers,
    validate_answer,
)
from cli_agent_orchestrator.services.provider_error_classifier import KIND_PROVIDER_ERROR
from cli_agent_orchestrator.services.settings_service import (
    SESSION_LABEL_MAX_LENGTH,
    SettingsUnreadableError,
)
from cli_agent_orchestrator.services.status_monitor import status_monitor
from cli_agent_orchestrator.services.step_output_store import _validate_key_part
from cli_agent_orchestrator.services.terminal_service import (
    HISTORY_UNAVAILABLE,
    TERMINAL_RANGE_MAX_LENGTH,
    HistoryUnavailableError,
    IdempotencyKeyNotFound,
    IdempotentCreateFailed,
    InputNotSentError,
    OutputMode,
    TerminalInputBlockedError,
    TerminalReattachError,
    _notify_elastic_terminal_ended,
)
from cli_agent_orchestrator.services.workflow_journal import (
    _TERMINAL_RUN_STATES as _JOURNAL_TERMINAL_RUN_STATES,
)
from cli_agent_orchestrator.services.workflow_journal import EventRow, GapMarker, StepRow
from cli_agent_orchestrator.services.worktree_service import WorktreeError
from cli_agent_orchestrator.telemetry import init_telemetry, shutdown_telemetry
from cli_agent_orchestrator.utils import delegation, server_lock
from cli_agent_orchestrator.utils.agent_profiles import load_agent_profile, resolve_provider
from cli_agent_orchestrator.utils.atomic_file import unlocked_atomic_write
from cli_agent_orchestrator.utils.delegation import DelegationCeilingError
from cli_agent_orchestrator.utils.forwarded_env import ForwardedEnvError, validate_forwarded_env
from cli_agent_orchestrator.utils.logging import install_access_log_redaction, setup_logging
from cli_agent_orchestrator.utils.path_validation import (
    resolve_and_validate_path,
    resolve_listable_path,
)
from cli_agent_orchestrator.utils.paths import WorkingDirectoryError, normalize_working_directory
from cli_agent_orchestrator.utils.skills import (
    SkillNameError,
    load_skill_content,
    validate_skill_name,
)
from cli_agent_orchestrator.utils.stop_hook import find_stop_hook
from cli_agent_orchestrator.utils.terminal import ensure_session_prefix, validate_tmux_name

logger = logging.getLogger(__name__)

TMUX_KEY_PATTERN = re.compile(
    r"^(?:Up|Down|Left|Right|Enter|Tab|Escape|Space|[A-Za-z0-9]|[CMS]-[A-Za-z0-9])$"
)
GRAPH_PROJECTION_TIMEOUT_S = 90.0


async def flow_daemon():
    """Background task to check and execute flows."""
    logger.info("Flow daemon started")
    while True:
        try:
            flows = flow_service.get_flows_to_run()
            for flow in flows:
                try:
                    executed = await flow_service.execute_flow(flow.name)
                    if executed:
                        logger.info(f"Flow '{flow.name}' executed successfully")
                    else:
                        logger.info(f"Flow '{flow.name}' skipped (execute=false)")
                except Exception as e:
                    logger.error(f"Flow '{flow.name}' failed: {e}")
        except Exception as e:
            logger.error(f"Flow daemon error: {e}")

        await asyncio.sleep(60)


async def opencode_inbox_delivery_daemon(registry: PluginRegistry) -> None:
    """Background task to wake OpenCode inbox delivery for pending messages."""
    logger.info("OpenCode inbox delivery poller started")
    while True:
        await asyncio.sleep(INBOX_POLLING_INTERVAL)
        try:
            await asyncio.to_thread(inbox_service.poll_opencode_pending_messages, registry)
        except Exception:
            logger.exception("OpenCode inbox delivery poller error")


async def inbox_reconciliation_daemon(registry: PluginRegistry) -> None:
    """Background task that recovers inbox messages the fast paths missed.

    Safety net for issue #131: the immediate (on POST) delivery path and the
    event-driven StatusMonitor pipeline can both miss a message when the receiver
    is already idle, leaving it PENDING forever. This sweep runs on a slower
    interval and re-attempts delivery for anything left pending past the grace
    window.
    """
    logger.info("Inbox reconciliation daemon started")
    while True:
        await asyncio.sleep(INBOX_RECONCILE_INTERVAL)
        try:
            await asyncio.to_thread(inbox_service.reconcile_orphaned_messages, registry)
        except Exception:
            logger.exception("Inbox reconciliation daemon error")
        try:
            await asyncio.to_thread(delegation_callback_service.sweep, registry)
        except Exception:
            logger.exception("Delegation callback sweep error")


async def ephemeral_sweep_daemon() -> None:
    """Background task that collects expired and abandoned ephemeral names (#1079).

    The startup pass runs in the lifespan before requests are served; this loop runs
    the periodic passes, which keep the bind-to-terminal-insert grace.
    """
    logger.info("Ephemeral sweep daemon started")
    while True:
        # Read inside the error handling: if this task died, the lifespan shutdown's
        # await would re-raise and skip every later shutdown step.
        try:
            interval = await asyncio.to_thread(ephemeral_service.sweep_interval_seconds)
        except Exception:
            logger.exception("Ephemeral sweep daemon error")
            interval = cast(int, ephemeral_service.EPHEMERAL_DEFAULTS["sweep_interval_seconds"])
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(ephemeral_service.sweep, False)
        except Exception:
            logger.exception("Ephemeral sweep daemon error")


async def telemetry_daemon() -> None:
    """Background task that keeps a telemetry receiver running while telemetry is on (#2197).

    The receiver has its own lifetime: it is never stopped here, and no launch waits for it.
    """
    from cli_agent_orchestrator.clients.database import list_terminal_ids
    from cli_agent_orchestrator.telemetry import launch as telemetry_launch

    while True:
        try:
            await asyncio.to_thread(telemetry_launch.look_after, list_terminal_ids)
        except Exception as exc:
            logger.warning("Telemetry round failed (%s)", type(exc).__name__)
        await asyncio.sleep(telemetry_launch.LOOK_AFTER_SECONDS)


async def kept_terminal_reaper_daemon(registry: PluginRegistry) -> None:
    """Background task that tears down kept children past their idle window (#1225).

    The same shape as ``ephemeral_sweep_daemon``: the work runs in a worker thread
    and every error is logged and swallowed, so this task cannot die and break the
    lifespan shutdown. The first pass runs at startup, so a window that ended while
    the server was down is honoured at once. With nothing kept a pass is one
    SELECT on an empty table.
    """
    logger.info("Kept-terminal reaper started")
    while True:
        try:
            await asyncio.to_thread(keep_service.reap, registry)
        except Exception:
            logger.exception("Kept-terminal reaper error")
        await asyncio.sleep(keep_service.REAPER_INTERVAL_SECONDS)


async def idle_timeout_sweep_daemon(registry: PluginRegistry) -> None:
    """Background task that closes child agents idle past ``terminal.idle_timeout`` (#89).

    The same shape as ``kept_terminal_reaper_daemon``: the pass runs in a worker
    thread and every error is logged and swallowed, so this task cannot die and break
    the lifespan shutdown. The setting is re-read on every pass, so turning it on or
    off takes effect within a minute without a restart. While it is off a pass is one
    settings read.
    """
    logger.info("Idle-timeout sweep started")
    while True:
        try:
            await asyncio.to_thread(cleanup_service.sweep_idle_terminals, registry)
        except Exception:
            logger.exception("Idle-timeout sweep error")
        await asyncio.sleep(cleanup_service.IDLE_SWEEP_INTERVAL_SECONDS)


# Response Models
class TerminalOutputResponse(BaseModel):
    output: str
    mode: str


class TerminalOutputRange(BaseModel):
    """Serialization view of an offset-ranged terminal-log read (U5 / #504, FR-4.3).

    Echoes the request's ``offset`` and the EFFECTIVE ``length`` (the clamped
    read window, so a caller can see it was capped) alongside the decoded
    ``data``. Not persisted — a read adapter over the existing per-terminal log.
    """

    terminal_id: str
    offset: int
    length: int
    data: str


def _spawn_primitive_for_create(body: Optional["_CreateMessageBody"], default: str) -> str:
    """The ``spawn_edges`` primitive of a create request (Data Foundation P0).

    Read from the delegation shape the request already carries, never from a
    new client field: ``delegation_kind`` marks a handoff, an ASSIGN first
    message an assign. Anything else is ``default`` for that route.
    """
    if body is not None:
        if getattr(body, "delegation_kind", None) == "handoff":
            return "handoff"
        if body.initial_message_orchestration_type == "assign":
            return "assign"
    return default


def _check_create_delegation(
    kind: Optional[str], message: Optional[str], initial: Optional[str], initial_type: Optional[str]
) -> None:
    if kind is not None:
        if message is None or initial is not None:
            raise ValueError("delegation_kind requires delegation_message and no initial_message")
    elif message is not None and not (initial is not None and initial_type == "assign"):
        raise ValueError("delegation_message requires delegation_kind or an ASSIGN initial_message")


class _CreateMessageBody(BaseModel):
    initial_message: Optional[str] = None
    initial_message_orchestration_type: Optional[str] = None


class CreateTerminalBody(_CreateMessageBody):
    """Optional JSON body for POST /sessions/{name}/terminals.

    Carries the deferred-init message payload OUT of the query string:
    prompt content can be large (URL-length 414 risk) and sensitive (query
    strings are routinely captured in HTTP access logs and traces). Routing
    fields (provider, defer_init, etc.) stay as query params; only the
    message content lives here.
    """

    description: Optional[str] = None
    delegation_message: Optional[str] = Field(default=None, min_length=1)
    delegation_kind: Optional[Literal["handoff"]] = None
    memory_pack: Optional[dict] = None
    task_id: Optional[str] = None

    @model_validator(mode="after")
    def validate_delegation(self) -> "CreateTerminalBody":
        _check_create_delegation(
            self.delegation_kind,
            self.delegation_message,
            self.initial_message,
            self.initial_message_orchestration_type,
        )
        return self


#: Request keys that name a caller on the create routes. The operator form of
#: the in-session create (``POST /sessions/{name}/terminals:operator``) refuses
#: every one of them, in the query string or the body, so an agent client
#: cannot fall into the operator branch while still carrying an identity.
_CALLER_IDENTITY_KEYS = ("caller_id", "caller_ceiling", "delegating_terminal_id")


class OperatorTerminalBody(BaseModel):
    """Optional JSON body for ``POST /sessions/{name}/terminals:operator``.

    Only ``description`` is read. ``extra="allow"`` is deliberate: the route
    inspects unknown keys so a body that carries ``caller_id``,
    ``caller_ceiling``, ``delegating_terminal_id`` or a callback environment is
    REFUSED with 400 rather than silently dropped, which is what pydantic's
    default ``extra="ignore"`` would do.
    """

    model_config = ConfigDict(extra="allow")

    description: Optional[str] = None


def _caller_identity_in_operator_request(
    request: Request, body: Optional[OperatorTerminalBody]
) -> List[str]:
    """Names of caller-identity fields present on an operator-form request.

    The operator form exists so a first-party operator client (the Web UI) can
    add a terminal to a session without a delegating terminal. A request that
    uses the operator path AND names a caller is the laundering shape: an agent
    asking to be recorded unbounded while still identifying itself. The route
    refuses it outright; a caller-identified create belongs on the sibling
    route, where the ceiling applies.
    """
    found = [key for key in _CALLER_IDENTITY_KEYS if key in request.query_params]
    extra = (body.model_extra or {}) if body is not None else {}
    found += [key for key in _CALLER_IDENTITY_KEYS if key in extra and key not in found]
    env_vars = extra.get("env_vars")
    if isinstance(env_vars, dict) and CALLBACK_TERMINAL_ID_ENV in env_vars:
        found.append(f"env_vars.{CALLBACK_TERMINAL_ID_ENV}")
    return found


def _check_group_size(group: Optional[List[str]]) -> Optional[List[str]]:
    """Enforce structural caps on ``group`` (call-me-ram, PR #433 review).

    ``group`` is written by the terminal's own agent via the ``update_group``
    MCP tool with no operator review in the loop; an uncapped array lets a
    worker grow the ``terminals.group`` TEXT column arbitrarily. Raises
    ``ValueError`` (surfaces as 422 at every call site below) rather than
    silently truncating — an over-cap request should fail loudly, not have
    part of the caller's intended group silently dropped.
    """
    if not group:
        return group
    if len(group) > TERMINAL_GROUP_MAX_ELEMENTS:
        raise ValueError(f"group has {len(group)} elements (max {TERMINAL_GROUP_MAX_ELEMENTS})")
    for element in group:
        if len(element) > TERMINAL_GROUP_ELEMENT_MAX_LEN:
            raise ValueError(
                f"group element {element!r} is {len(element)} chars "
                f"(max {TERMINAL_GROUP_ELEMENT_MAX_LEN})"
            )
    return group


def _check_metadata_size(metadata: Optional[Dict]) -> Optional[Dict]:
    """Enforce a max-encoded-bytes cap on ``metadata`` (call-me-ram, PR #433 review).

    ``metadata`` is a free-form dict the running agent writes about itself via
    the ``update_metadata`` MCP tool; an unbounded ``Dict[str, Any]`` lets a
    worker grow the ``terminals.metadata`` TEXT column arbitrarily, amplified
    into every sibling's ``list_siblings`` response. Measured on the same
    ``json.dumps`` encoding actually persisted (``WORKFLOW_MAX_SPEC_BYTES``
    precedent), not e.g. a naive ``len(str(metadata))``.
    """
    if not metadata:
        return metadata
    encoded_len = len(json.dumps(metadata).encode("utf-8"))
    if encoded_len > TERMINAL_METADATA_MAX_BYTES:
        raise ValueError(
            f"metadata is {encoded_len} bytes encoded (max {TERMINAL_METADATA_MAX_BYTES})"
        )
    return metadata


class CreateSessionBody(_CreateMessageBody):
    """Optional JSON body for POST /sessions.

    Reuses the terminal-creation message payload and keeps operator-forwarded
    environment variables in the request body, preserving the existing
    ``{"env_vars": {...}}`` wire shape.

    ``group``/``metadata`` are the #432 discovery fields (see
    ``UpdateGroupBody``/``UpdateMetadataBody`` below for their dedicated PATCH
    counterparts). They live here — rather than as separate top-level
    ``Body(embed=True)`` params — so this endpoint keeps its single flat JSON
    body wire shape (adding a second embedded body param would force FastAPI
    to nest everything under a ``"body"`` key, breaking existing callers that
    already POST ``{"env_vars": ..., "initial_message": ...}`` at the top
    level, e.g. ``ops_mcp_server/server.py``'s ``_launch_session_impl``).
    """

    description: Optional[str] = None
    env_vars: Optional[Dict[str, str]] = None
    group: Optional[List[str]] = None
    metadata: Optional[Dict] = None
    # Delegation ceiling asserted by a caller on ANOTHER node (assign with
    # target_host). This node has no row for that caller, so the client sends
    # its own stored ceiling and the created terminal is bounded by it
    # (utils/delegation.py). Rejected (400) together with a local caller.
    caller_ceiling: Optional[List[str]] = None
    inject_memory_at_start: bool = False

    @field_validator("env_vars")
    @classmethod
    def validate_env_vars(cls, v: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        """Apply the shared forwarded-env rules at the HTTP boundary.

        ``cao launch --env`` and the ops-MCP tool already validate before
        sending, but a direct HTTP caller reached ``TmuxClient._merge_extra_env``
        unchecked, where a violating key was dropped with only a server-side
        warning. Rejecting here makes the loader/shell/interpreter denylist
        (``LD_PRELOAD``, ``BASH_ENV``, ...) a 422 instead of a silent drop.
        The shared messages name the key and rule only, never the value.
        """
        if v is None:
            return v
        try:
            return validate_forwarded_env(v)
        except ForwardedEnvError as exc:
            raise ValueError(str(exc)) from None

    @field_validator("group")
    @classmethod
    def validate_group(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        return _check_group_size(v)

    @field_validator("metadata")
    @classmethod
    def validate_metadata(cls, v: Optional[Dict]) -> Optional[Dict]:
        return _check_metadata_size(v)

    delegation_message: Optional[str] = Field(default=None, min_length=1)
    delegation_kind: Optional[Literal["handoff"]] = None
    memory_pack: Optional[dict] = None
    # Data Foundation P0, lineage only: the CAO_TERMINAL_ID of the shell that asked
    # for this launch. Never a caller identity, never a ceiling key, and ignored
    # unless it names a local terminal row (terminal_service._resolve_spawn_parent).
    launched_from_terminal_id: Optional[str] = Field(default=None, max_length=64)
    # `cao launch --workplace` (#1648): give this Claude Code conductor the backlog's Stop hook.
    # Operator only. The server builds the command; the request names only the workplace.
    stop_hook_workplace: Optional[str] = Field(default=None, pattern=r"^[a-z0-9-]{1,64}$")

    @model_validator(mode="after")
    def validate_delegation(self) -> "CreateSessionBody":
        _check_create_delegation(
            self.delegation_kind,
            self.delegation_message,
            self.initial_message,
            self.initial_message_orchestration_type,
        )
        return self


def _check_stop_hook(
    body: CreateSessionBody, provider: Optional[str], agent_profile: str, caller_id: Optional[str]
) -> None:
    if caller_id or body.launched_from_terminal_id or body.caller_ceiling is not None:
        raise ValueError("stop_hook_workplace is for an operator's own launch")
    provider = provider or resolve_provider(agent_profile, fallback_provider="kiro_cli")
    if provider != ProviderType.CLAUDE_CODE.value:
        raise ValueError(f"stop_hook_workplace needs claude_code (got provider '{provider}')")
    if find_stop_hook() is None:
        raise ValueError("stop_hook_workplace: this CAO install has no cao-stop-hook program")


RESUME_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,63}\Z")


def _validate_resume_session_id(value: str) -> None:
    """Validate a ``resume_session_id`` at the request boundary.

    The id is interpolated into the provider's shell command
    (``claude --resume <sid>``), so the charset is restricted to the shape
    Claude Code actually emits (UUID-like) — no whitespace, quoting, or
    shell metacharacters.

    Raises:
        ValueError: ``value`` does not match RESUME_SESSION_ID_RE.
    """
    if not RESUME_SESSION_ID_RE.match(value):
        raise ValueError(
            "invalid resume_session_id: expected 8-64 chars of [A-Za-z0-9._-] "
            "starting with an alphanumeric"
        )


def _validate_model_id(value: str) -> None:
    """Validate a ``model`` override at the request boundary (PR #501 review).

    Shared by ``RunStepRequest.model`` (field_validator below) and the
    ``/sessions/{session_name}/terminals`` ``model`` query param, so both
    entry points into ``terminal_service.create_terminal`` apply the same
    rule. Raises ``ValueError``; callers translate that into the transport
    -appropriate error (FastAPI 422 for a Pydantic field_validator, an
    explicit 400 for the query-param call site — see that endpoint).

    Raises:
        ValueError: ``value`` exceeds MODEL_ID_MAX_LEN or contains a
            character outside MODEL_ID_RE (whitespace, control characters,
            and shell/quoting metacharacters are all rejected).
    """
    if len(value) > MODEL_ID_MAX_LEN:
        raise ValueError(f"model exceeds the {MODEL_ID_MAX_LEN}-char cap")
    if not re.fullmatch(MODEL_ID_RE, value):
        raise ValueError(f"model {value!r} is invalid (must match {MODEL_ID_RE!r})")


class UpdateGroupBody(BaseModel):
    """Request body for ``PATCH /terminals/{id}/group`` (#432).

    ``group`` is required (no default) so an omitted field is rejected with
    422 rather than silently treated the same as an explicit ``null`` —
    clearing the group is always an explicit choice (``null`` or ``[]``),
    never an accident of a partial/empty body (Copilot review, PR #433).
    """

    group: Optional[List[str]]

    @field_validator("group")
    @classmethod
    def validate_group(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        return _check_group_size(v)


class UpdateMetadataBody(BaseModel):
    """Request body for ``PATCH /terminals/{id}/metadata`` (#432).

    Called by the running agent itself via the ``update_metadata`` MCP tool.

    ``metadata`` is required (no default) for the same reason as
    ``UpdateGroupBody.group`` above: an omitted field is rejected with 422
    instead of being indistinguishable from an explicit clearing ``null``
    (Copilot review, PR #433).
    """

    metadata: Optional[Dict]

    @field_validator("metadata")
    @classmethod
    def validate_metadata(cls, v: Optional[Dict]) -> Optional[Dict]:
        return _check_metadata_size(v)


class MarkInboxReadBody(BaseModel):
    """Request body for ``POST /terminals/{id}/inbox/messages/read`` (#1904)."""

    ids: List[Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]] = Field(
        min_length=1, max_length=100
    )


class UpdateDescriptionBody(BaseModel):
    """Require the key; explicit null clears the description, omission is invalid."""

    description: Optional[str]


class RunStepRequest(BaseModel):
    """Request body for the combined step-execution endpoint (N0, #312)."""

    description: Optional[str] = None
    provider: str = Field(description="Provider type (e.g. 'kiro_cli', 'claude_code')")
    agent: Optional[str] = Field(default=None, description="Installed agent profile name")
    prompt: str = Field(description="Prompt to send (caller applies any prompt shaping first)")
    session_name: Optional[str] = Field(
        default=None,
        description="Existing session to create the terminal in; auto-generated if None",
    )
    reuse_terminal_id: Optional[str] = Field(
        default=None, description="Reuse an existing terminal (skips create + teardown)"
    )
    teardown: bool = Field(
        default=True,
        description="Delete the created terminal after the step (ignored when reusing)",
    )
    timeout: float = Field(
        default=600.0,
        description=(
            "Completion budget in seconds; excludes user-answer waiting when "
            "timeout_excludes_waiting is true"
        ),
        gt=0,
    )
    working_directory: Optional[str] = Field(
        default=None, description="Working directory for a freshly created terminal"
    )
    caller_id: Optional[str] = Field(
        default=None,
        description="Supervisor terminal ID to record for structural callback routing (#284)",
    )
    allowed_tools: Optional[list[str]] = Field(
        default=None,
        description=(
            "Resolved allowed-tools list for a freshly created terminal (handoff "
            "inheritance). Checked against the caller's recorded delegation ceiling; "
            "a list wider than the caller may delegate is refused with 403."
        ),
    )
    caller_ceiling: Optional[list[str]] = Field(
        default=None,
        description=(
            "Delegation ceiling asserted by a caller on another node (handoff with "
            "target_host), which has no row here. Bounds the created terminal exactly "
            "as a stored ceiling would. Rejected with 400 together with caller_id."
        ),
    )
    use_worktree: bool = Field(
        default=False,
        description=(
            "Issue #100 Phase 1: provision an isolated git worktree for a freshly "
            "created terminal instead of sharing working_directory as given. "
            "Requires the resolved directory to be inside a git repository."
        ),
    )
    env_vars: Optional[Dict[str, str]] = Field(
        default=None,
        description=(
            "Workflow identity env vars injected into a freshly created terminal. "
            "Keys are restricted to the WORKFLOW_ENV_ALLOWLIST (NFR-SEC-4); "
            "values are validated but never echoed in error bodies."
        ),
    )
    model: Optional[str] = Field(
        default=None,
        description=(
            "Explicit per-call model override for a freshly created terminal "
            "(ignored when reusing a terminal), applied ahead of the agent "
            "profile's own static model field. Lets a caller pin a specific "
            "model for one worker without a dedicated agent profile."
        ),
    )
    recovery: Optional[RecoveryPolicy] = Field(
        default=None,
        description=(
            "What this step's author declares about re-running it (issue #583, "
            "FR-5/FR-7), passed to the replay gate as the declared policy. "
            "Absent means UNDECLARED, which is a distinct state and never "
            "coerced to 'manual': the two differ at the gate's rule 2 and at its "
            "catch-all. "
            "Typed as the enum so an unknown value is REJECTED with 422 at the "
            "boundary rather than silently downgraded to undeclared, which "
            "would change the verdict (SR-6)."
        ),
    )

    @field_validator("env_vars")
    @classmethod
    def validate_env_vars(cls, v: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        """Per-key checks for the env-var injection surface (U2/C6, A2).

        Check order is load-bearing (security-requirements.md): allowlist ->
        length cap -> control chars -> shared validator. Error messages name
        the KEY and the violated rule only — the supplied VALUE is never
        echoed into a 422 body (NFR-SEC-2 extended to the error path).
        """
        if v is None:
            return v
        for key, value in v.items():
            if key not in WORKFLOW_ENV_ALLOWLIST:
                raise ValueError(
                    f"env var key '{key}' not in allowlist "
                    f"{{{', '.join(sorted(WORKFLOW_ENV_ALLOWLIST))}}}"
                )
            # Pre-regex defense-in-depth, NOT redundancy: bounds the input
            # O(1) before any regex evaluation and bounds what can be staged
            # into a terminal environment regardless of future regex changes.
            # Do not simplify away as duplicate validation (the effective
            # accepted length is 64 via WORKFLOW_NAME_RE downstream).
            if len(value) > WORKFLOW_ENV_VALUE_MAX_LEN:
                raise ValueError(
                    f"value for '{key}' exceeds the {WORKFLOW_ENV_VALUE_MAX_LEN}-char cap"
                )
            # Values land in a tmux session environment — escape-sequence
            # injection into a terminal is the concrete threat.
            if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
                raise ValueError(f"value for '{key}' contains control characters")
            try:
                _validate_key_part(value, key)
            except ValueError:
                # The shared validator's message interpolates the VALUE;
                # re-raise with a key-name-only message so the supplied value
                # never round-trips into the 422 body (NFR-SEC-4 sanitized
                # error rule). `from None` drops the value-bearing cause.
                raise ValueError(
                    f"value for '{key}' is invalid (must be a 1-64 char "
                    + "[A-Za-z0-9_-] identifier)"
                ) from None
        return v

    @field_validator("model")
    @classmethod
    def validate_model(cls, v: Optional[str]) -> Optional[str]:
        """See ``_validate_model_id`` -- the boundary check the model
        override needs (PR #501 review): the value reaches a provider's
        launch-command builder, shlex-quoted before delivery (so classic
        word-splitting is not reachable) but a control character or newline
        surviving quoting into the command string is still a delivery
        hazard this codebase already guards against elsewhere."""
        if v is None:
            return v
        _validate_model_id(v)
        return v

    @model_validator(mode="after")
    def validate_env_var_shape(self) -> "RunStepRequest":
        """Cross-field checks (U2/C6, A3) — all surface as FastAPI-native 422s.

        RUN_ID <-> GENERATION is a symmetric required pair (ADR-9/10): an
        unanchored generation token — or a run id without its fence — would
        silently no-op the stale-generation fence. STEP_ID requires RUN_ID
        (a step key with no run to journal under is meaningless; RUN_ID
        without STEP_ID is allowed for run-row-level calls).
        """
        keys = set(self.env_vars or {})
        has_run = "CAO_WORKFLOW_RUN_ID" in keys
        has_gen = "CAO_WORKFLOW_GENERATION" in keys
        if has_run and not has_gen:
            raise ValueError("CAO_WORKFLOW_RUN_ID requires CAO_WORKFLOW_GENERATION (required pair)")
        if has_gen and not has_run:
            raise ValueError("CAO_WORKFLOW_GENERATION requires CAO_WORKFLOW_RUN_ID (required pair)")
        if "CAO_WORKFLOW_STEP_ID" in keys and not has_run:
            raise ValueError("CAO_WORKFLOW_STEP_ID requires CAO_WORKFLOW_RUN_ID")
        if self.claim_id is not None and self.reuse_terminal_id:
            raise ValueError("claim_id cannot be used with reuse_terminal_id")
        if self.env_vars and self.reuse_terminal_id:
            # run_agent_step documents env injection as ignored on reused
            # terminals — a silently dropped RUN_ID/GENERATION fence token is
            # the quiet identity failure NFR-SEC-4 exists to prevent (BR-8).
            raise ValueError(
                "env_vars cannot be injected into a reused terminal "
                "(env injection only applies to freshly created terminals)"
            )
        return self

    engine: Optional[KiroEngine] = Field(
        default=None,
        description="Explicit Kiro engine for this child step ('kas' is an alias of 'v3')",
    )

    job_id: Optional[str] = Field(
        default=None,
        description=(
            "Caller-generated opaque identifier for this job (issue #447). "
            "When present, the server persists state and result under this key "
            "so the caller can retrieve the result via GET /handoff-results/{job_id} "
            "if the transport times out before the response arrives. "
            "Must be a 32-character lowercase hex string (uuid4().hex)."
        ),
    )

    claim_id: Optional[str] = None

    @field_validator("job_id", "claim_id")
    @classmethod
    def _validate_job_id(cls, v: Optional[str], info: ValidationInfo) -> Optional[str]:
        if v is None:
            return v
        if not re.fullmatch(r"[0-9a-f]{32}", v):
            raise ValueError(
                f"{info.field_name} must be a 32-character lowercase hex string (e.g. uuid4().hex)"
            )
        return v

    delegation_message: Optional[str] = Field(default=None, min_length=1)
    orchestration_type: Optional[Literal["handoff"]] = None
    memory_pack: Optional[dict] = None
    agent_spec: Optional[dict[str, Any]] = Field(
        default=None, description="Ephemeral agent declared by a script step"
    )
    timeout_excludes_waiting: bool = Field(
        default=False,
        description=(
            "Pause the completion timeout while awaiting a user answer; "
            "waiting is unlimited unless max_waiting is set"
        ),
    )
    max_waiting: Optional[float] = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description="Maximum total seconds awaiting user answers when timeout_excludes_waiting is true",
    )
    produces: Optional[list[str]] = Field(
        default=None,
        min_length=1,
        max_length=MAX_LEAVES,
        description=(
            "Files this step has to write, relative to its working directory. The step "
            "fails with kind 'produces_failed' unless each one is new or changed since the "
            "step began, not empty and at most 64 MiB. Rejected with 422 together with "
            "use_worktree or reuse_terminal_id."
        ),
    )

    @model_validator(mode="after")
    def validate_waiting_timeout(self) -> "RunStepRequest":
        if self.max_waiting is not None and not self.timeout_excludes_waiting:
            raise ValueError("max_waiting requires timeout_excludes_waiting")
        return self

    @model_validator(mode="after")
    def validate_produces(self) -> "RunStepRequest":
        """The files are read before the terminal exists, so its directory must be known."""
        if self.produces is not None and (self.use_worktree or self.reuse_terminal_id is not None):
            raise ValueError("produces cannot be combined with use_worktree or reuse_terminal_id")
        return self

    @model_validator(mode="after")
    def validate_delegation(self) -> "RunStepRequest":
        if (self.agent is None) == (self.agent_spec is None):
            raise ValueError("exactly one of agent and agent_spec is required")
        if self.agent_spec is not None:
            for field in ("reuse_terminal_id", "allowed_tools", "claim_id"):
                if getattr(self, field) is not None:
                    raise ValueError(f"agent_spec cannot be combined with {field}")
        if (self.orchestration_type is None) != (self.delegation_message is None):
            raise ValueError("orchestration_type and delegation_message must travel together")
        if self.orchestration_type is not None and self.reuse_terminal_id is not None:
            raise ValueError("delegation fields cannot be combined with reuse_terminal_id")
        return self


class RunStepResponse(BaseModel):
    """Response wrapping an ``AgentStepResult`` from ``run_agent_step``.

    ``replayed`` is the one exception to that wrapping: a replayed response is
    built from a STORED ``StepResultEnvelope``, and no ``run_agent_step`` call
    happened at all (issue #583, FR-1).
    """

    terminal_id: Optional[str] = Field(
        description=(
            "The terminal the step ran in. Null only on a replayed response whose "
            "stored attempt failed before its terminal existed."
        ),
    )
    last_message: str
    memory_briefing: Optional[dict] = Field(default=None, exclude_if=lambda value: value is None)
    memory_written: Optional[list[dict[str, str]]] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    memory_receipt_error: Optional[str] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    status: str
    torn_down: bool = Field(
        default=False,
        description=(
            "True only when the server deleted the worker terminal it created "
            "(issue #1203). Defaults to False, so an older server that omits it "
            "reads as not torn down."
        ),
    )
    replayed: bool = Field(
        default=False,
        description=(
            "True when this result was REPLAYED from the workflow journal "
            "instead of executed (issue #583, FR-1). Defaulted to False, so "
            "every existing response and consumer is unchanged. It is "
            "load-bearing rather than cosmetic: a replayed response carries the "
            "ORIGINAL terminal_id, which names a terminal that no longer "
            "exists (or null if the stored attempt failed before its terminal "
            "existed), and this flag is the only thing that stops a consumer "
            "reading, writing to, or waiting on a dead id."
        ),
    )
    kept_until: Optional[datetime] = Field(
        default=None,
        description=(
            "Set only when a handoff's worker was KEPT instead of torn down "
            "(terminal.keep_finished, issue #1225): the end of its keep window. "
            "Absent from the body otherwise."
        ),
    )
    keep_note: Optional[str] = Field(
        default=None,
        description=(
            "Set only while keeping finished agents is on and it applied to this "
            "worker: one sentence saying whether it was kept and why, including any "
            "kept agent torn down to stay within the per-session cap. Absent otherwise."
        ),
    )
    waited_seconds: Optional[float] = Field(
        default=None,
        description="Seconds observed awaiting user answers when timeout_excludes_waiting is true",
    )


class WorkflowValidateRequest(BaseModel):
    """Request body for ``POST /workflows/validate`` (Bolt 2, N2).

    TWO FORMS, EXACTLY ONE OF THEM (issue #583 Bolt 3, ``authoring-mcp-tools``):

    * ``path`` — the original form, unchanged. Extension-based dispatch, ``_safe_spec_path``
      containment, and every existing caller (including ``cao workflow validate``) sends this.
    * ``source`` — spec TEXT, validated in memory. Added so an **agent can validate a draft
      before creating it**, which is the validate-then-create order FR-10's sequence wants. A
      source body has no extension to dispatch on, so ``tier`` says how to read it: ``"python"``
      (the default) lints it as a script, ``"yaml"`` runs the YAML grammar check.

    ``path`` became optional at the model level so ``source`` can stand alone; the handler enforces
    exactly-one, so neither and both are 400s rather than silently preferring one. Making it optional is
    NOT a relaxation of the old contract — a body carrying only ``path`` behaves identically. ``tier``
    applies only to the source form: a path dispatches on its extension, so ``tier`` with ``path`` is a
    400 rather than a second, conflicting answer to the same question.
    """

    path: Optional[str] = Field(
        default=None, description="Filesystem path to the workflow spec file (YAML or Python)"
    )
    source: Optional[str] = Field(
        default=None,
        description="Spec source text, validated without needing a file on disk",
    )
    tier: Literal["python", "yaml"] = Field(
        default="python",
        description="How to validate 'source': 'python' (the default) or 'yaml'. Source form only.",
    )


class WorkflowCreateRequest(BaseModel):
    """Request body for ``POST /workflows`` (issue #583 Bolt 3, ``authoring-cli-verbs``).

    Carries the spec's SOURCE TEXT rather than a path, because the caller may be a CLI on the same
    machine or an MCP client elsewhere and only the server may decide where a spec lands — the whole
    point of ADR-583-11. A path here would also be a containment problem the service layer already
    solved for the destination.

    ``tier`` picks the file type, and the service picks the extension from it: ``"python"`` (the
    default, which the CLI and MCP tools send by omission) writes ``<name>.py``; ``"yaml"`` writes
    ``<name>.yaml``.
    """

    name: str = Field(description="Bare workflow name (no path, no extension)")
    source: str = Field(description="The spec's full source text (Python or YAML, per 'tier')")
    tier: Literal["python", "yaml"] = Field(
        default="python", description="Spec tier: 'python' (the default) or 'yaml'"
    )


class WorkflowUpdateRequest(BaseModel):
    """Request body for ``PUT /workflows/{name}`` (issue #583 Bolt 3, ``authoring-cli-verbs``).

    ``expected_hash`` is REQUIRED and is never derived server-side. It is the caller's assertion about
    what it believes it is replacing, and that assertion is the entire mechanism: a hash computed from
    the file about to be overwritten would always match, so the check would pass unconditionally and a
    concurrent edit between read and write is exactly what would slip through. FR-8's second criterion
    (issue #583), closed by ``stale-update-rejection``.

    The name rides the PATH rather than the body, matching ``DELETE /workflows/{name}``. ``tier`` says
    which tier the caller means to replace; it defaults to ``"python"``.
    """

    source: str = Field(description="The spec's full source text (Python or YAML, per 'tier')")
    expected_hash: str = Field(
        description="The content_hash the caller believes the spec currently has"
    )
    tier: Literal["python", "yaml"] = Field(
        default="python", description="Spec tier: 'python' (the default) or 'yaml'"
    )


class WorkflowUpgradeRequest(BaseModel):
    """Request body for ``POST /workflows/{name}/upgrade``.

    Only the hash: the server computes the upgraded text from the file itself, so this
    route can confirm an upgrade but never write text of the caller's own.
    """

    expected_hash: str = Field(
        description="The content_hash GET /workflows/{name}/upgrade returned for the file"
    )


class StepOutputRequest(BaseModel):
    """Request body for the structured-return endpoint (Bolt 2, N4, C5).

    For the synthetic-key MVP there is no run record, so the step's
    ``output_schema`` arrives WITH the request (F2) rather than being re-resolved
    from a run aggregate.
    """

    output: Dict = Field(description="The worker-emitted JSON output for the step")
    output_schema: Optional[Dict] = Field(
        default=None, description="The step's JSON-Schema (Draft 2020-12); None = no validation"
    )


class _WorkflowCallerKwargs(TypedDict, total=False):
    """The one keyword ``_workflow_caller_kwargs`` may forward.

    A TypedDict rather than ``Dict[str, str]`` so that ``**``-unpacking it into a
    workflow entry point type-checks against that entry point's ``caller_id``
    parameter only; a plain ``Dict[str, str]`` could, as far as mypy knows, fill
    any parameter (``decisions``, say) with a ``str``.
    """

    caller_id: str


def _workflow_caller_kwargs(caller_id: Optional[str]) -> _WorkflowCallerKwargs:
    """``{"caller_id": ...}`` when a terminal started the run, else ``{}``.

    The workflow service entry points take ``caller_id`` as an optional keyword;
    forwarding it only when present keeps the operator path (no caller) a
    byte-identical call, so existing callers and test doubles with the original
    positional signature keep working.
    """
    return {"caller_id": caller_id} if caller_id else {}


class WorkflowRunRequest(BaseModel):
    """Request body for ``POST /workflows/runs`` (Bolt 3, N5, C5)."""

    name_or_path: str = Field(description="Workflow name (indexed) or path to a spec YAML file")
    inputs: Dict = Field(
        default_factory=dict, description="Run inputs validated against spec.inputs"
    )
    run_id: Optional[str] = Field(
        default=None,
        description="Optional run id (matches WORKFLOW_NAME_RE); auto-generated if omitted",
    )
    working_directory: Optional[str] = Field(
        default=None,
        description=(
            "Optional project root for a script run: the script's working directory and "
            "the directory whose repository state is fingerprinted for approval. Defaults "
            "to cao-server's working directory. Ignored for YAML workflows."
        ),
    )

    @field_validator("working_directory")
    @classmethod
    def validate_working_directory(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not value or "\x00" in value or value.startswith("~") or not os.path.isabs(value):
            raise ValueError("working_directory must be a non-empty absolute path without NUL or ~")
        return value

    caller_id: Optional[TerminalId] = Field(
        default=None,
        description=(
            "Terminal that is starting this run (the MCP workflow tools send their "
            "CAO_TERMINAL_ID). Every agent step the run creates is bounded by that "
            "terminal's recorded delegation ceiling; a step profile wider than it "
            "fails the step. Omitted for operator-started runs."
        ),
    )


class ResumeRunRequest(BaseModel):
    """Request body for ``POST /workflows/runs/{run_id}/resume`` (issue #583, FR-7).

    The route had no body before this unit; it stays OPTIONAL so every existing
    caller — the CLI, the MCP tool, an operator with ``curl`` — keeps working
    unchanged with no body at all.

    ``decisions`` is typed ``Dict[str, str]`` and NOT ``Dict[str, RecoveryDecision]``
    ON PURPOSE (SR-4/BR-10). Pydantic would reject an unknown value at the boundary
    with a 422 and a schema-shaped message, while a mistyped decision must land on
    **400** with a message naming the offending ``step_id``, produced by the ONE
    validator all three surfaces share (``parse_decision``, reached through
    ``workflow_journal.apply_decisions``). Validating here as well would put a second
    implementation of the closed set on the path that must agree with it.
    """

    decisions: Optional[Dict[str, str]] = Field(
        default=None,
        description=(
            "Per-step recovery decisions for a halted script run: "
            "step_id -> 'rerun' (re-execute) | 'skip' (use the stored result). "
            "Applied before the script is spawned; an unknown step id or value is a "
            "400 and applies nothing at all."
        ),
    )
    caller_id: Optional[TerminalId] = Field(
        default=None,
        description=(
            "Terminal that is resuming this run; the re-run steps are bounded by its "
            "recorded delegation ceiling (see WorkflowRunRequest.caller_id)."
        ),
    )


class StepReplayRequest(BaseModel):
    """Request body for ``POST /workflows/runs/{run_id}/steps/{step_id}:replay`` (#640)."""

    caller_id: Optional[TerminalId] = Field(
        default=None,
        description=(
            "Terminal replaying this step; the replayed worker is bounded by its "
            "recorded delegation ceiling (see WorkflowRunRequest.caller_id)."
        ),
    )
    prompt_override: Optional[str] = Field(
        default=None,
        description=(
            "Replacement prompt TEMPLATE for this one replay; {{workflow.inputs.*}} and "
            "{{steps.*.output.*}} references in it still resolve against the recorded "
            "run. Omit to reuse the snapshotted step prompt."
        ),
    )


class GraphExportRequest(BaseModel):
    """Request body for ``POST /graph/{provider}/export`` (U4, Issue #348)."""

    sink: str = Field(description="Registered sink name (resolved via get_sink; KeyError -> 404)")
    dest: str = Field(
        description=(
            "Export destination, confined UNDER the configured graph-export root "
            "(CAO_GRAPH_EXPORT_ROOT). Treated as a path RELATIVE to that root; an "
            "absolute path is accepted only if it already resolves under the root, "
            "otherwise the export is rejected (400). Traversal/symlink escapes are "
            "rejected via safe_join_under_base."
        )
    )
    options: dict = Field(
        default_factory=dict,
        description="Opaque per-sink options forwarded as **options; the route never inspects them",
    )


class StepOutputResponse(BaseModel):
    """Response for the structured-return endpoint — mirrors the stored record."""

    validated: bool
    errors: List[str]
    state: str


# ---------------------------------------------------------------------------
# U3 (issue #504) — inspection + event-replay read models (serialization views,
# NOT new persistence: domain-entities.md is explicit). ``EventRow``/``GapMarker``
# are owned by U1 (workflow_journal) and reused here unchanged; ``RunRow`` /
# ``StepRow`` shapes are read via the existing DAL helpers and never altered
# (BR-2, additive-only). These models exist only to give the two read routes a
# stable, documented JSON contract for the web surface (U8) and #505's clients.
# ---------------------------------------------------------------------------
class StepResultView(BaseModel):
    """A settled step's final answer, read from its ``result_json`` envelope (the run view).

    ``text`` is the envelope's ``last_message``: the step's last terminal answer with
    secrets redacted (``redacted``) and capped at ``WORKFLOW_JOURNAL_RESULT_MAX_BYTES``
    (``truncated``). ``status`` is the status the envelope recorded, ``completed`` for a
    step that answered and the step state (``failed``, ``skipped``) for one that settled
    without an answer, whose ``text`` is empty.
    """

    text: str
    status: str
    truncated: bool
    redacted: bool


class StepInspection(BaseModel):
    """One step's durable projection inside a ``RunInspection`` (FR-5.1).

    A UNION superset of the pre-U3 ``StepStatus`` step shape (``id`` / ``state``
    / ``attempts``, which #505's status/result clients read) enriched with U1's
    ``StepRow`` columns (``output_json``, ``error``, ``error_kind``,
    ``terminal_id``, ``reprompted``, ``call_fingerprint``). ``id`` is the step
    identifier (== ``StepRow.step_id``); it is kept as ``id`` (not renamed to
    ``step_id``) so the existing endpoint's step contract is preserved
    byte-for-byte and only ADDED to (BR-2). A pre-U1 row surfaces the additive
    columns as ``None``.

    ``terminal_id`` is set from the moment the step's terminal exists, while it runs.
    ``result`` is the step's final answer parsed from its ``result_json`` envelope, or
    ``None`` when the row has none (not settled yet, or settled before the run view) or
    the envelope does not parse.

    ``output_json``, ``error`` and ``result`` carry step text and are NOT gated by
    ``workflow_journal_capture_output`` — see the payload-posture note on
    ``get_workflow_run_endpoint`` before adding a consumer or a log line.
    """

    id: str
    state: str
    attempts: int
    output_json: Optional[str] = None
    error: Optional[str] = None
    error_kind: Optional[str] = None
    terminal_id: Optional[str] = None
    reprompted: Optional[int] = None
    call_fingerprint: Optional[str] = None
    result: Optional[StepResultView] = None


class StepScreenView(BaseModel):
    """``GET /workflows/runs/{run_id}/steps/{step_id}/screen``: a running step's screen.

    Plain text with no escape codes: the visible pane plus scrollback above it, at most
    ``WORKFLOW_STEP_SCREEN_MAX_LINES`` lines and ``WORKFLOW_STEP_SCREEN_MAX_BYTES``, with
    secrets redacted. ``captured_at`` is an ISO-8601 UTC time.
    """

    terminal_id: str
    text: str
    truncated: bool
    redacted: bool
    captured_at: str


class StepTranscriptView(BaseModel):
    """``GET /workflows/runs/{run_id}/steps/{step_id}/transcript``: a finished step's text.

    The last ``WORKFLOW_STEP_TRANSCRIPT_MAX_BYTES`` of the terminal's saved
    ``.scrollback`` file, from a line start, with secrets redacted. ``truncated`` means
    the file holds more than ``text``.
    """

    terminal_id: str
    text: str
    truncated: bool
    redacted: bool


class RunInspection(BaseModel):
    """Enriched run inspection (FR-5.1, domain-entities RunInspection).

    A UNION superset of the existing ``get_run_status`` snapshot: it preserves
    the snapshot fields #505 reads (``run_id``, ``state``, ``current_step_id``,
    ``steps``) and ADDS the run metadata (``workflow_name``, ``started_at``,
    ``finished_at``, ``tier``) plus richer per-step projections. Assembled from
    ``get_run`` + ``get_steps`` with the journal fallback on a cache miss (BR-1),
    so it is journal-authoritative (NFR-DUR-1) — never dependent on
    ``run_registry`` holding an entry.
    """

    run_id: str
    workflow_name: str
    state: str
    current_step_id: Optional[str] = None
    started_at: str
    finished_at: Optional[str] = None
    tier: str
    steps: List[StepInspection] = Field(default_factory=list)


class EventTimelinePage(BaseModel):
    """A batch page of a run's ordered event timeline (FR-5.2, BR-3/BR-4/BR-6).

    ``events`` and ``gaps`` come verbatim from U1's ``read_events_with_gaps``
    (seq-ordered, deterministic, dedupe-free; declared holes travel WITH the
    events and are never renumbered away). ``next_after_seq`` is the max seq
    returned — the reconnect/next-page cursor; ``None`` when the page is empty
    (a caught-up follower, BR-6). This is the BATCH read; U4 (Bolt 3) will add
    SSE live-follow over the SAME path and cursor — see the route seam comment.
    """

    events: List[EventRow] = Field(default_factory=list)
    gaps: List[GapMarker] = Field(default_factory=list)
    next_after_seq: Optional[int] = None


# ---------------------------------------------------------------------------
# U6 (issue #504) — run-comparison + diagnostic-bundle export views (FR-8, FR-9).
# Read/export serialization shapes ONLY (domain-entities.md: "no new persistent
# entity"); every field is assembled from U1's durable DAL (``get_run`` /
# ``get_steps`` / ``read_events_with_gaps``) with NO ``run_registry`` dependency
# (journal-authoritative, BR-6). ``EventRow`` / ``GapMarker`` are reused verbatim
# from U1. No new persistence, no edit to any existing model.
# ---------------------------------------------------------------------------
class StepComparisonSide(BaseModel):
    """One run's projection of an aligned step inside a ``RunComparison`` (FR-8.1).

    The per-side metrics the comparison juxtaposes: ``attempts`` and ``state`` /
    ``error_kind`` / ``reprompted`` carry the failure/retry behaviour;
    ``duration_ms`` is the sum of the step's event ``elapsed_ms`` (durations are
    derived, never persisted); ``provider`` / ``agent_profile`` are the config the
    step ran under (last non-null among the step's events); ``validation`` is the
    step's last non-null validation outcome. All optional fields degrade to
    ``None`` where a swallowed/absent event left the datum unrecorded.
    """

    attempts: int
    duration_ms: Optional[int] = None
    provider: Optional[str] = None
    agent_profile: Optional[str] = None
    validation: Optional[str] = None
    state: str
    error_kind: Optional[str] = None
    reprompted: Optional[int] = None


class StepComparison(BaseModel):
    """One aligned step across the two runs (FR-8.1, BR-1).

    ``status`` is ``aligned`` when the step is present in BOTH runs, ``added``
    when present only in the compare run (absent in the baseline), and
    ``removed`` when present only in the baseline (absent in the compare run) —
    a step present in one run and absent in the other is ALWAYS surfaced, never
    silently dropped (BR-1). ``a`` is the baseline side, ``b`` the compare side;
    the missing side is ``None`` on an added/removed row.
    """

    step_id: str
    status: str
    a: Optional[StepComparisonSide] = None
    b: Optional[StepComparisonSide] = None


class OutputDiff(BaseModel):
    """A reference-level output/artifact difference for an aligned step (BR-2).

    Output/artifact differences are compared at the ``output_ref`` REFERENCE
    level, never by diffing payloads (payloads are not inlined). ``a_refs`` /
    ``b_refs`` are the distinct ``output_ref`` references each run's events carry
    for the step; an entry is emitted only when the two reference sets differ.
    """

    step_id: str
    a_refs: List[str] = Field(default_factory=list)
    b_refs: List[str] = Field(default_factory=list)


class RunComparison(BaseModel):
    """Compare two runs by aligned step (FR-8, domain-entities RunComparison).

    ``baseline_run_id`` is the path run id; ``compare_run_id`` is the ``against``
    query id. ``steps`` aligns by ``step_id`` (deterministically sorted);
    ``output_diffs`` carries the reference-level output/artifact differences
    (BR-2). Assembled from the durable journal for both runs — a comparison never
    partially succeeds against a missing side (BR-8: unknown/deleted ``against``
    -> 404, decided at the route).
    """

    baseline_run_id: str
    compare_run_id: str
    steps: List[StepComparison] = Field(default_factory=list)
    output_diffs: List[OutputDiff] = Field(default_factory=list)


class StepOutcome(BaseModel):
    """A step's terminal outcome inside a ``DiagnosticBundle`` (FR-9.1).

    Always-on execution metadata (NFR-SEC-1): ``state`` and the structured
    ``error_kind`` are recorded regardless of the output-capture posture — this
    row carries NO free-text output.
    """

    step_id: str
    state: str
    error_kind: Optional[str] = None


class BundleEnvironment(BaseModel):
    """Provider / agent / engine metadata for a run's bundle (FR-9.1).

    Distinct non-null values observed across the run's durable events, sorted for
    a deterministic export. Lists (not scalars) so a multi-step run whose steps
    ran under different providers/agents/engines is represented losslessly.
    """

    providers: List[str] = Field(default_factory=list)
    agent_profiles: List[str] = Field(default_factory=list)
    engines: List[str] = Field(default_factory=list)


class TerminalReference(BaseModel):
    """A reference to a terminal-log offset range (BR-2, FR-4.2).

    A REFERENCE only — ``terminal_id`` plus the byte-offset range the event
    recorded; the complete terminal log is NEVER copied into the bundle. Resolving
    a range to its bytes is U5's offset-ranged terminal-log read, called by a
    consumer later, never inlined here.
    """

    terminal_id: str
    offset_start: Optional[int] = None
    offset_len: Optional[int] = None


class BundleReferences(BaseModel):
    """Terminal + artifact references for a bundle (BR-2, FR-1.3/FR-4.2).

    References, not payloads: ``terminals`` are ``(terminal_id, offsets)``
    references, ``artifacts`` are the distinct ``output_ref`` strings the events
    carry. No terminal-log content and no artifact payload is inlined.
    """

    terminals: List[TerminalReference] = Field(default_factory=list)
    artifacts: List[str] = Field(default_factory=list)


class BundleExcerpt(BaseModel):
    """A retention-safe, size-limited excerpt of a step's output (BR-5, BR-9).

    Present ONLY when output capture is enabled (BR-9): each excerpt is the
    step's output passed through U7's capture gate + the ``sanitize_output``
    cap-and-mark SANITIZER (NFR-SEC-4/6). With capture disabled (the default), the
    bundle carries NO excerpts — metadata + references only.

    "Sanitizer", NOT "redactor": ``sanitize_output`` performs transport hygiene —
    control-character stripping and size capping with a truncation marker. It does
    NOT detect or remove secrets. A credential inside a step's output survives it
    verbatim. The excerpt is retention-safe in SIZE, not in CONTENT.
    """

    step_id: str
    excerpt: str


class DiagnosticBundle(BaseModel):
    """A run's troubleshooting export bundle (FR-9, domain-entities DiagnosticBundle).

    Contains EVERY FR-9.1 section (BR-3): the spec identifier + content hash, the
    SANITIZED inputs (BR-4 — size-capped and control-char-stripped, NOT
    secret-redacted: a credential passed as a workflow input comes back verbatim),
    the ordered event timeline with declared gaps, the
    step outcomes + structured errors, provider/agent/engine environment metadata,
    terminal + artifact references (BR-2), and retention-safe excerpts (BR-5,
    capture-gated per BR-9). Reconstructable from the durable journal ALONE
    (BR-6, FR-9.2) — no ``run_registry`` dependency — so it is usable after a
    restart and by a support user who was not at the machine. ``capture_enabled``
    declares the posture so a reader knows whether ``excerpts`` was gated off.
    """

    spec_id: str
    spec_content_hash: str
    inputs: str
    events: List[EventRow] = Field(default_factory=list)
    gaps: List[GapMarker] = Field(default_factory=list)
    step_outcomes: List[StepOutcome] = Field(default_factory=list)
    environment: BundleEnvironment
    references: BundleReferences
    excerpts: List[BundleExcerpt] = Field(default_factory=list)
    capture_enabled: bool


class SkillContentResponse(BaseModel):
    """Response model for a skill content lookup."""

    name: str
    content: str


class WorkingDirectoryResponse(BaseModel):
    """Response model for terminal working directory."""

    working_directory: Optional[str] = Field(
        description="Current working directory of the terminal, or None if unavailable"
    )


class InstallAgentProfileRequest(BaseModel):
    """Request body for installing an agent profile.

    ``env_vars`` travels in the JSON body rather than as a query parameter so
    that any secrets callers inject are not written to HTTP access logs.

    ``provider`` may be omitted (None): the install service then honours the
    profile's frontmatter ``provider:`` key, falling back to the default
    provider — the same flag > frontmatter > default precedence as the CLI.

    ``content`` carries a profile document the client read itself (the web
    UI's file picker), the HTTP equivalent of ``cao install ./agent.md``.
    The server still never reads a path: ``source`` must then be a bare
    profile name (the file's stem), and the text goes to ``install_agent``
    as ``profile_content``, the same import shape the CLI uses.
    """

    source: str
    provider: Optional[str] = None
    env_vars: Optional[Dict[str, str]] = None
    content: Optional[str] = Field(
        default=None,
        max_length=262_144,
        description=(
            "Profile markdown to import under the bare name in `source`, "
            "instead of resolving `source` as a name or URL"
        ),
    )


# Scaffold templates are identified as ``category/name`` (e.g.
# ``aws/stepfunction``). Constraining that identifier with an allowlist pattern
# at the API boundary rejects traversal attempts before they reach the scaffold
# service — which independently re-checks containment via ``_check_containment``.
# Allowlist rather than denylist is deliberate: a denylist of dot sequences is
# always incomplete.
TEMPLATE_NAME_PATTERN = r"^[A-Za-z0-9_-]+/[A-Za-z0-9_-]+$"


class TemplateConfigRequest(BaseModel):
    """Request body for the non-mutating template validate and preview routes."""

    template: str = Field(
        pattern=TEMPLATE_NAME_PATTERN,
        max_length=128,
        description="Template identifier in 'category/name' form, e.g. 'aws/stepfunction'",
    )
    config: Dict[str, Any] = Field(
        default_factory=dict,
        description="Flat config values matching the template's JSON-Schema",
    )


class TemplateSummary(BaseModel):
    """Public template metadata. Excludes the internal filesystem path."""

    name: str
    description: str


class ValidateTemplateConfigResponse(BaseModel):
    """Outcome of validating a config against a template's JSON-Schema."""

    valid: bool
    errors: List[str] = Field(default_factory=list)


class PreviewTemplateResponse(BaseModel):
    """A rendered profile. Returned to the caller and never written to disk."""

    template: str
    content: str


class ProfileValidationRequest(BaseModel):
    """Request body for the non-mutating profile validate route."""

    content: str = Field(
        max_length=262_144,
        description="Full profile markdown, including YAML frontmatter",
    )


class ProfileValidationMessage(BaseModel):
    """One validation finding.

    ``path`` is the dotted frontmatter location for JSON-Schema errors and is
    absent for convention checks that are not tied to a single key.
    """

    severity: Literal["error", "warning"]
    message: str
    path: Optional[str] = None


class ProfileValidationResponse(BaseModel):
    """Outcome of validating a profile's frontmatter.

    ``valid`` is False only when at least one error-severity finding is
    present. Warnings are advisory and do not invalidate a profile, so a
    client should block a save on errors alone.

    ``params`` is the profile's ``params`` block as the model reads it from the
    submitted text, in the shape ``GET /agents/profiles/{name}`` returns. It is
    built from validated declarations, never from the parsed YAML.
    """

    valid: bool
    messages: List[ProfileValidationMessage] = Field(default_factory=list)
    params: Optional[Dict[str, Dict[str, Any]]] = Field(
        default=None,
        description=(
            "The params block, in declaration order: each declaration always carries "
            "type and required, and default, description and enum only when set. An "
            "empty block is {}. Null when the frontmatter has no params key, when a "
            "finding is an error at params or below it, when an error stopped the "
            "checks before they finished the block, or when the block takes more "
            "than 64 KB as JSON."
        ),
    )


class ProfileCreateRequest(BaseModel):
    """Request body for ``POST /agents/profiles``.

    ``name`` is explicit rather than parsed out of ``content`` so the conflict
    target is unambiguous even when the document is malformed. When the
    frontmatter also declares a ``name`` the two must agree; see
    ``_assert_frontmatter_name_matches``.
    """

    name: str = Field(description="Profile name, used as the local-store filename stem")
    content: str = Field(
        max_length=262_144,
        description="Full profile markdown, including YAML frontmatter",
    )


class ProfileReplaceRequest(BaseModel):
    """Request body for ``PUT /agents/profiles/{name}``.

    No ``name`` field: the path parameter is authoritative. Frontmatter that
    declares a different name is rejected rather than silently renaming.
    """

    content: str = Field(
        max_length=262_144,
        description="Full profile markdown, including YAML frontmatter",
    )


class ProfileWriteResponse(BaseModel):
    """Outcome of a profile create or replace.

    ``warnings`` carries advisory findings that did not block the write, so a
    client can surface them after a successful save. Errors never reach here;
    they reject the request with 400.
    """

    name: str
    warnings: List[ProfileValidationMessage] = Field(default_factory=list)


class ProfileSourceResponse(BaseModel):
    """A profile's document exactly as stored, with placeholders intact.

    Distinct from ``GET /agents/profiles/{name}``, which returns the *parsed and
    resolved* profile. That response runs ``resolve_env_vars`` over the raw text
    before parsing, so managed ``${VAR}`` placeholders come back as their
    substituted values. Round-tripping that through a write would persist
    resolved secrets into a plaintext profile, so an editor must read from here.
    """

    name: str
    content: str


class MemorySummary(BaseModel):
    """Memory list entry. Excludes file_path (absolute server filesystem path)."""

    key: str
    scope: str
    scope_id: Optional[str] = Field(
        description="Native for session/agent, derived from storage path for project, None for global"
    )
    memory_type: str
    tags: str
    created_at: datetime
    updated_at: datetime
    source_kind: str = "native"
    source_path: Optional[str] = None
    indexed_at: Optional[datetime] = None
    index_freshness: Optional[str] = None
    content_truncated: bool = False


class MemoryDetail(MemorySummary):
    """Full memory view — adds the latest wiki section content."""

    content: str


class CreateFlowRequest(BaseModel):
    """Request model for creating a flow."""

    name: str
    schedule: str
    agent_profile: str
    provider: str = "kiro_cli"
    prompt_template: str
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Prevent path traversal — flow name becomes a filename."""
        if "/" in v or "\\" in v or ".." in v:
            raise ValueError("Flow name must not contain '/', '\\', or '..'")
        return v

    @field_validator("schedule", "agent_profile", "provider")
    @classmethod
    def validate_no_control_characters(cls, v: str) -> str:
        """Prevent YAML frontmatter injection — a newline could otherwise
        smuggle extra keys (e.g. script) into the serialized file."""
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in v):
            raise ValueError("must not contain control characters")
        return v

    @field_validator("agent_profile", "provider")
    @classmethod
    def validate_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty")
        return v


class FlowDefinitionInput(BaseModel):
    """Lax body for ``POST /flows/validate``: every field accepts any JSON value, so a bad
    value (a number, null, a list) reaches the validator and comes back as a field error
    instead of a body-parse 422.

    It has no ``script`` field on purpose: validate must never probe a path.
    """

    name: Any = ""
    schedule: Any = ""
    agent_profile: Any = ""
    provider: Any = "kiro_cli"
    # Left out means "not given", which validate reports as required, as create does.
    prompt_template: Any = None


class UpdateFlowRequest(BaseModel):
    """Body of ``PUT /flows/{name}``; every field optional, unknown fields (``script``) refused."""

    model_config = ConfigDict(extra="forbid")

    schedule: Optional[str] = None
    agent_profile: Optional[str] = None
    provider: Optional[str] = None
    prompt_template: Optional[str] = None


def _reconcile_memory_at_startup() -> None:
    """Apply bounded memory repair and keep server startup resilient."""
    format_repair_error: Optional[Callable[[Exception], str]] = None
    try:
        from cli_agent_orchestrator.services import memory_reconciliation

        format_repair_error = memory_reconciliation.format_repair_error
        repair_report = memory_reconciliation.reconcile_memory_startup()
        if repair_report is not None:
            logger.info(repair_report.summary_text())
    except Exception as exc:
        report = getattr(exc, "report", None)
        if report is not None:
            logger.error(
                "%s; automatic memory repair was incomplete; run `cao memory repair --apply`",
                report.summary_text(),
            )
        else:
            error_detail = (
                format_repair_error(exc) if format_repair_error is not None else type(exc).__name__
            )
            logger.error(
                "automatic memory repair failed (%s); run `cao memory repair --apply`",
                error_detail,
            )


def _seed_default_skills_at_startup() -> None:
    """Seed newly packaged skills without overwriting an existing installation."""
    try:
        seeded_count = seed_default_skills()
        if seeded_count:
            logger.info("Seeded %d new builtin skill(s).", seeded_count)
    except Exception as exc:
        logger.warning(
            "automatic builtin skill seeding failed (%s); run `cao init` to retry",
            type(exc).__name__,
        )


def _sweep_workflow_runs_at_startup() -> None:
    """Run the workflow run-journal retention sweep once at startup (NFR-SEC-3).

    ``sweep_runs`` is already best-effort internally (enumeration failures return
    0, a per-run delete failure is logged and the sweep continues), so this only
    adds a defensive outer guard: a maintenance sweep must never prevent the
    server from starting.
    """
    from cli_agent_orchestrator.services import workflow_retention

    try:
        pruned = workflow_retention.sweep_runs()
        if pruned:
            logger.info("workflow retention: pruned %d run(s) at startup", pruned)
    except Exception as e:  # noqa: BLE001 — never block startup on a maintenance sweep
        logger.warning("workflow retention sweep failed at startup: %s", e)


async def _prime_host_sampler_if_enabled() -> None:
    """Take the host CPU baseline at start-up, only when the AG-UI surface is on.

    Without it the first real host sample has no CPU window and reports no ``cpu_percent``.
    """
    if _agui_enabled():
        from cli_agent_orchestrator.services.host_resources import prime_host_sampler

        await asyncio.to_thread(prime_host_sampler)


def _backlog_hint() -> None:
    """Best effort: ask the backlog for a debounced refresh. Never fails the caller."""
    try:
        from cli_agent_orchestrator.services.backlog import refresh as backlog_refresh

        backlog_refresh.hint()
    except Exception as exc:
        logger.debug("Backlog refresh hint failed: %s", type(exc).__name__)


def _sweep_tasks_at_startup() -> None:
    try:
        from cli_agent_orchestrator.services.settings_service import is_tasks_enabled

        if is_tasks_enabled():
            from cli_agent_orchestrator.services.task_service import release_orphans

            release_orphans()
    except Exception as exc:
        logger.warning("Task startup release failed: %s", type(exc).__name__)


async def sweep_events_daily() -> None:
    from cli_agent_orchestrator.services import event_store

    while True:
        try:
            event_settings = settings_service.get_event_settings()
            await asyncio.to_thread(
                event_store.sweep,
                retention_days=event_settings["retention_days"],
                retention_max_rows=event_settings["retention_max_rows"],
            )
        except Exception:
            logger.warning("Event retention sweep failed", exc_info=True)
        # Also with the switch off, so receipts recorded earlier still age out.
        try:
            from cli_agent_orchestrator.services import memory_usage_receipt

            await asyncio.to_thread(memory_usage_receipt.sweep)
        except Exception as exc:
            logger.warning("Memory usage receipt sweep failed: %s", type(exc).__name__)
        await asyncio.sleep(86400)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events."""
    logger.info("Starting CLI Agent Orchestrator server...")
    setup_logging()
    # Scrub credential query params (``?access_token=`` / ``?ticket=``) from
    # uvicorn's access log before any request is served. Installed here — not
    # only in ``main()`` — so the imported-app deployment path
    # (``uvicorn cli_agent_orchestrator.api.main:app``) is covered too. Idempotent.
    install_access_log_redaction()
    # The same deployment path never runs main()'s uvicorn exit hook, so wrap the
    # signal handlers uvicorn has installed by now: a stop then reaches the open
    # AG-UI streams before uvicorn waits for their connections.
    from cli_agent_orchestrator.services.agui import ambient_run as _ambient_run_hook

    _ambient_run_hook.install_signal_stop_hook()
    await _prime_host_sampler_if_enabled()
    # issues #406 / #709: exactly one cao-server per CAO_HOME_DIR. Taken before
    # the database, the recovery sweeps, the terminal registry, the status
    # monitor and uvicorn's port bind (uvicorn binds after lifespan startup), so
    # a second server never touches shared state. The port is the only guard
    # otherwise, and a different --port sidesteps it. Refusal is loud: the
    # message names the owning process and the process exits non-zero. There is
    # no escape hatch on purpose. ``main()`` stores the resolved port on
    # ``app.state``; the imported-app path falls back to CAO_API_PORT.
    try:
        server_lock_handle = server_lock.acquire_server_lock(
            port=getattr(app.state, "server_port", None) or SERVER_PORT
        )
    except server_lock.ServerLockHeldError as exc:
        logger.error("refusing to start: %s", exc.message().splitlines()[0])
        server_lock.refuse(exc)
    logger.info("Holding server lock %s (pid %d)", server_lock_handle.path, os.getpid())
    # issue #583 Bolt 3 (``approval-enforcement-default``): report the approval gate's RESOLVED state
    # AND the mechanism that decided it. A malformed settings file fails closed, so the source tells
    # the operator why enforcement remains ON and how to recover. Logs only the boolean and a member
    # of the closed source set -- never a settings value or file contents. Failure-isolated like the
    # telemetry init below so it can never block boot.
    try:
        _posture = settings_service.resolve_workflow_approval_posture()
        if _posture.source == settings_service.GATE_SOURCE_READ_FAILURE:
            logger.warning(
                "workflow approval gate: ON (settings.json unreadable or undecodable; repair it and "
                "restart or reload the server)"
            )
        elif _posture.source == settings_service.GATE_SOURCE_INVALID_SETTINGS:
            logger.warning(
                "workflow approval gate: ON (settings.json approval configuration is invalid; repair "
                "it and restart or reload the server)"
            )
        else:
            logger.info(
                "workflow approval gate: %s (source: %s)",
                "ON" if _posture.required else "OFF",
                _posture.source,
            )
    except Exception:
        logger.warning("could not resolve the workflow approval posture at startup", exc_info=True)
    # OpenTelemetry (ported): opt-in — no-op unless OTEL_SDK_DISABLED=false.
    # Safe to call unconditionally; failure-isolated so it never blocks boot.
    try:
        init_telemetry(OTEL_SERVICE_NAME)
    except Exception:
        logger.warning("OTel telemetry init failed; continuing", exc_info=True)
    try:
        init_db()
    except Exception:
        # An incomplete database is never served; the error says what to do.
        server_lock_handle.release()
        raise
    from cli_agent_orchestrator.security import auth as backlog_auth

    backlog_mode, backlog_attempts_mode, backlog_numbers = (
        settings_service.get_backlog_activation_settings(
            not backlog_auth.is_auth_enabled() or backlog_auth.is_local_token_mode()
        )
    )
    backlog_attempts = None
    backlog_wake = None
    if backlog_mode == "effective":
        from cli_agent_orchestrator.constants import DATABASE_FILE
        from cli_agent_orchestrator.services.backlog.migration import (
            migrate,
            migrate_attempts,
            migrate_wakes,
        )
        from cli_agent_orchestrator.services.backlog.refresh import (
            AttemptSettings,
            RefreshCoordinator,
        )
        from cli_agent_orchestrator.services.backlog.wakes import WakeSettings

        backlog_wake = WakeSettings.from_numbers(backlog_numbers)

        backlog_attempts = AttemptSettings(
            backlog_attempts_mode,
            (backlog_numbers["external_ttl_seconds"] or 0) * 1000,
            (backlog_numbers["reservation_seconds"] or 0) * 1000,
            backlog_numbers["max_heavy"] or 0,
            backlog_numbers["mcp_enabled"] == 1,
        )
        try:
            migrate(DATABASE_FILE)
            if backlog_attempts.active:
                migrate_attempts(DATABASE_FILE)
            if backlog_wake.active:
                migrate_wakes(DATABASE_FILE)
        except sqlite3.Error:
            server_lock_handle.release()
            raise RuntimeError("backlog schema migration failed") from None
        if not backlog_attempts.active:
            # Attempts off: never serve a slice 2 state left by an earlier on period.
            try:
                RefreshCoordinator(DATABASE_FILE).reproject_without_attempts()
            except Exception as exc:
                logger.error("Backlog attempts re-projection failed (%s)", type(exc).__name__)
                server_lock_handle.release()
                raise RuntimeError("backlog attempts re-projection failed") from None
    _sweep_tasks_at_startup()
    from cli_agent_orchestrator.utils import agent_profiles

    agent_profiles.warn_reserved_installed_profiles()
    # First, because both sweeps below and every reader need a readable record.
    await terminal_service.repair_damaged_initial_deliveries()
    # Deferred-init tasks are process-local.  Recover any external-owner rows
    # left pending by a prior cao-server crash/restart into durable ERROR before
    # background cleanup can mistake them for ordinary ghosts.
    deferred_init_recovery_task: Optional[asyncio.Task] = None
    recovery_complete = await terminal_service.recover_interrupted_deferred_init_external_owners()
    # Likewise for the initial message a deferred-init terminal was created with:
    # a row still ``pending`` belongs to a task the previous process owned, so
    # settle it as failed/interrupted before any client can wait on it (#566).
    initial_delivery_recovery_complete = (
        await terminal_service.recover_interrupted_initial_deliveries()
    )
    if not initial_delivery_recovery_complete:
        logger.warning(
            "Initial-delivery restart sweep was incomplete; stranded pending rows may remain"
        )
    if not recovery_complete:
        # A transient SQLite/read failure during startup used to strand the
        # missed rows forever. Retry only until one complete scan succeeds.
        # terminal_service's current-process fence prevents these retries from
        # classifying newly-created live deferred inits as restart survivors.
        deferred_init_recovery_task = asyncio.create_task(
            terminal_service.retry_interrupted_deferred_init_external_owners()
        )
    from cli_agent_orchestrator.decisions.egress import set_settings_loader
    from cli_agent_orchestrator.decisions.engine import DecisionEngine
    from cli_agent_orchestrator.decisions.registry import DeciderRegistry
    from cli_agent_orchestrator.decisions.settings import DecisionSettings, load_settings
    from cli_agent_orchestrator.decisions.shadow import ShadowRunner
    from cli_agent_orchestrator.decisions.store import DecisionStore

    decision_settings = load_settings(environment=dict(os.environ))
    decision_environment = dict(os.environ)

    def decision_settings_loader() -> DecisionSettings:
        return load_settings(environment=decision_environment)

    set_settings_loader(decision_settings_loader)
    decision_store = DecisionStore()
    decision_store.sweep()
    decision_registry = DeciderRegistry()
    decision_runner = ShadowRunner(
        decision_store,
        max_concurrent=decision_settings.max_concurrent,
        max_pending=decision_settings.max_pending,
    )
    app.state.decision_engine = DecisionEngine(
        decision_registry,
        decision_store,
        decision_runner,
        settings_loader=decision_settings_loader,
    )
    # Logs the resolved threshold, timeouts, point states and deciders, then each change.
    app.state.decision_engine.log_settings(decision_settings)
    decision_settings_task = asyncio.create_task(app.state.decision_engine.watch_settings())
    _seed_default_skills_at_startup()
    _reconcile_memory_at_startup()
    registry = PluginRegistry()
    await registry.load()
    app.state.plugin_registry = registry

    # Waits that the last shutdown cut off between two commits (#1904). After the
    # recoveries above have settled first tasks, and before the consumers and sweeps start.
    await asyncio.to_thread(delegation_callback_service.recover_waits_after_restart, registry)

    # Ephemeral residue (#1079). Awaited, so this pass ends before any request is served
    # and can collect a launched row whose terminal vanished without waiting the grace.
    try:
        await asyncio.to_thread(ephemeral_service.sweep, True)
    except Exception:  # noqa: BLE001 — never block startup on a maintenance sweep
        logger.warning("ephemeral startup sweep failed", exc_info=True)

    # Run cleanup in background
    asyncio.create_task(asyncio.to_thread(cleanup_old_data))
    asyncio.create_task(cleanup_expired_memories())
    # Workflow run-journal retention (#504, NFR-SEC-3). Without this the sweep
    # had NO production caller and the advertised age/run-count retention never
    # ran, so the event log grew without bound. Startup-time and best-effort,
    # matching cleanup_old_data above: sweep_runs never raises (read failures
    # degrade to a 0-run no-op) and bounds are read from settings.
    asyncio.create_task(asyncio.to_thread(_sweep_workflow_runs_at_startup))
    event_sweep_task = asyncio.create_task(sweep_events_daily())

    # Start flow daemon as background task
    daemon_task = asyncio.create_task(flow_daemon())

    # Register event loop with event bus for thread-safe publishing
    loop = asyncio.get_running_loop()
    bus.set_loop(loop)

    # Start event bus consumers as background tasks
    status_monitor_task = asyncio.create_task(status_monitor.run())
    log_writer_task = asyncio.create_task(log_writer.run())
    inbox_service_task = asyncio.create_task(inbox_service.run(registry))
    delegation_callback_task = asyncio.create_task(delegation_callback_service.run(registry))
    logger.info("Event bus consumers started (StatusMonitor, LogWriter, InboxService)")

    # Re-attach FIFO output pipelines for surviving pipe-pane terminals (#1438).
    # Runs after the deferred-init, initial-delivery, and ephemeral sweeps so
    # stranded or residue rows are not re-attached, and after bus.set_loop +
    # consumer startup so StatusMonitor/LogWriter receive output and seeded status.
    try:
        await asyncio.to_thread(terminal_service.reattach_surviving_terminals)
    except Exception:  # noqa: BLE001 — never block startup on terminal re-attach
        logger.warning("surviving terminal re-attach failed", exc_info=True)

    # Start ApprovalBridge when AG-UI surface is enabled
    approval_bridge_task: Optional[asyncio.Task] = None
    from cli_agent_orchestrator.services.agui_enablement import agui_surface_enabled

    if agui_surface_enabled():
        from cli_agent_orchestrator.services.agui.approval_bridge import ApprovalBridge
        from cli_agent_orchestrator.services.agui.base import InProcessUiEmitter
        from cli_agent_orchestrator.services.agui.handoff_approval import (
            AgentHandoffWithApproval,
            TerminalServiceAnswerDelivery,
        )

        approval_emitter = InProcessUiEmitter()
        approval_construct = AgentHandoffWithApproval(
            emitter=approval_emitter,
            # Deliver resolved decisions to the waiting CLI via the tmux input
            # path so approve/deny/edit actually reach the terminal (not just
            # mark the interrupt resolved).
            answer_delivery=TerminalServiceAnswerDelivery(),
            # The rendered screen now. Three Claude Code approves read the row the cursor
            # is on when the operator answers: the plan walk to "Yes, manually approve
            # edits", the trust Enter on "Yes, I trust this folder" and the Enter on a
            # row that is exactly "Yes". Without it those dialogs are deny only.
            get_screen_fn=status_monitor.get_screen_text,
        )
        approval_bridge = ApprovalBridge(construct=approval_construct)
        app.state.approval_bridge = approval_bridge
        approval_bridge_task = asyncio.create_task(approval_bridge.run())
        logger.info("ApprovalBridge started")

    # Start temporary OpenCode inbox poller. GH #115 tracks replacing this
    # provider-specific wakeup path with a unified delivery engine.
    opencode_inbox_task = asyncio.create_task(opencode_inbox_delivery_daemon(registry))

    # Start provider-agnostic reconciliation sweep for orphaned PENDING messages
    # the immediate and event-driven status paths missed (issue #131).
    inbox_reconcile_task = asyncio.create_task(inbox_reconciliation_daemon(registry))
    ephemeral_sweep_task = asyncio.create_task(ephemeral_sweep_daemon())
    telemetry_task = asyncio.create_task(telemetry_daemon())
    # #1225: report an ON or invalid keep setting once, then reap kept children.
    keep_service.log_startup_posture()
    kept_reaper_task = asyncio.create_task(kept_terminal_reaper_daemon(registry))
    # #89: report an ON or invalid idle-timeout setting once, then sweep idle children.
    cleanup_service.log_idle_timeout_posture()
    idle_sweep_task = asyncio.create_task(idle_timeout_sweep_daemon(registry))

    # Herdr delivers inbox via its own socket events; the tmux backend uses the
    # FIFO -> EventBus pipeline (StatusMonitor / LogWriter / InboxService) started
    # above. Start the herdr inbox service only when the herdr backend is active
    # (additive; no-op for tmux). See #271.
    herdr_inbox_task: Optional[asyncio.Task] = None
    backend = get_backend()
    if isinstance(backend, HerdrBackend):
        svc: HerdrInboxService

        def deliver_inbox(terminal_id: str, source: str = "herdr") -> int:
            # Runs on the event loop too, where a wait blocks events for every terminal.
            # So do not wait for the delivery lock, and when the readiness gate is
            # closed, schedule the read of a held pane instead of doing it here.
            return inbox_service.deliver_pending(
                terminal_id,
                registry=registry,
                source=source,
                wait_for_lock=False,
                deferred_pane_hold_check=svc.schedule_pane_hold_check,
            )

        svc = HerdrInboxService(
            herdr_session=backend.herdr_session,
            delivery_callback=deliver_inbox,
        )
        set_herdr_inbox_service(svc)
        herdr_inbox_task = asyncio.create_task(svc.start())
        logger.info("Herdr inbox service started")
    elif isinstance(backend, HerdrAppBackend):
        # herdr-app: the same delivery path, driven by herdr-core events.

        def deliver_app_inbox(terminal_id: str) -> None:
            inbox_service.deliver_pending(terminal_id, registry=registry)

        app_svc = HerdrAppInboxService(backend, deliver_app_inbox)
        set_herdr_inbox_service(app_svc)
        herdr_inbox_task = asyncio.create_task(app_svc.start())
        logger.info("Herdr app inbox service started")

    if backlog_mode == "off":
        yield
    else:
        from cli_agent_orchestrator.api.backlog import serve
        from cli_agent_orchestrator.constants import DATABASE_FILE

        async with serve(backlog_mode, app, DATABASE_FILE, backlog_attempts, backlog_wake):
            yield

    # AG-UI ambient streams: backstop for launches whose shutdown reaches the
    # lifespan before the streams close (uvicorn waits for connections first).
    from cli_agent_orchestrator.services.agui import ambient_run as _ambient_run

    _ambient_run.request_stop(sticky=False)

    # Stop the event inbox service (herdr or herdr-app) on shutdown
    if herdr_inbox_task is not None:
        herdr_inbox_task.cancel()
        try:
            await herdr_inbox_task
        except asyncio.CancelledError:
            pass
        set_herdr_inbox_service(None)
        logger.info("Herdr inbox service stopped")
    if isinstance(backend, HerdrAppBackend):
        # One `hc connect` child per terminal CAO typed into: end them with the server.
        backend.close_inputs()

    if deferred_init_recovery_task is not None:
        deferred_init_recovery_task.cancel()
        try:
            await deferred_init_recovery_task
        except asyncio.CancelledError:
            pass

    # Cancel consumer tasks on shutdown
    status_monitor_task.cancel()
    log_writer_task.cancel()
    inbox_service_task.cancel()
    delegation_callback_task.cancel()
    # Cancel approval bridge on shutdown
    if approval_bridge_task is not None:
        approval_bridge_task.cancel()
        try:
            await approval_bridge_task
        except asyncio.CancelledError:
            pass
    # Cancel daemon on shutdown
    daemon_task.cancel()
    event_sweep_task.cancel()
    await asyncio.gather(event_sweep_task, return_exceptions=True)

    try:
        await asyncio.gather(
            status_monitor_task,
            log_writer_task,
            inbox_service_task,
            delegation_callback_task,
            daemon_task,
            return_exceptions=True,
        )
    except asyncio.CancelledError:
        pass

    # Cancel OpenCode inbox poller on shutdown
    opencode_inbox_task.cancel()
    try:
        await opencode_inbox_task
    except asyncio.CancelledError:
        pass

    # Cancel inbox reconciliation sweep on shutdown
    inbox_reconcile_task.cancel()
    try:
        await inbox_reconcile_task
    except asyncio.CancelledError:
        pass

    # Cancel the periodic ephemeral sweep on shutdown. A pass already running in its
    # worker thread finishes on its own; each row change is its own transaction.
    ephemeral_sweep_task.cancel()
    try:
        await ephemeral_sweep_task
    except asyncio.CancelledError:
        pass

    telemetry_task.cancel()  # The receiver itself goes on.
    await asyncio.gather(telemetry_task, return_exceptions=True)

    # Same for the kept-terminal reaper (#1225).
    kept_reaper_task.cancel()
    try:
        await kept_reaper_task
    except asyncio.CancelledError:
        pass

    # And the idle-timeout sweep (#89).
    idle_sweep_task.cancel()
    try:
        await idle_sweep_task
    except asyncio.CancelledError:
        pass

    # Stop the pipe-pane liveness watchdog thread (issue #388). It is a plain
    # threading.Thread (not asyncio), so join it directly rather than via
    # asyncio.gather with the tasks above.
    fifo_manager.stop_watchdog()

    decision_settings_task.cancel()
    await asyncio.gather(decision_settings_task, return_exceptions=True)
    await decision_runner.close()
    await decision_registry.close()
    await registry.teardown()
    # OpenTelemetry (ported): flush + shut down exporters (no-op when disabled).
    try:
        shutdown_telemetry()
    except Exception:
        logger.warning("Error shutting down OTel telemetry", exc_info=True)
    logger.info("Shutting down CLI Agent Orchestrator server...")
    # Last: the kernel would drop it at exit anyway, but releasing explicitly
    # lets an in-process restart (tests) re-acquire without a process boundary.
    server_lock_handle.release()


def get_plugin_registry(request: Request) -> PluginRegistry:
    """Return the plugin registry stored on the FastAPI application state."""

    return cast(PluginRegistry, request.app.state.plugin_registry)


# Values that indicate ``TERM`` is effectively unusable and must be overridden
# rather than inherited by the tmux attach subprocess. ``dumb`` is the common
# fallback that containers and devcontainers ship with when no real terminal
# is attached. Empty string and missing key behave the same way.
_UNUSABLE_TERM_VALUES = frozenset({"", "dumb"})
_DEFAULT_PTY_TERM = "xterm-256color"


def _build_pty_env() -> Dict[str, str]:
    """Build the env handed to the tmux PTY attach subprocess.

    Copies the parent process environment so cao-server's normal config
    (PATH, HOME, AWS_*, etc.) reaches tmux, and forces ``TERM`` to a usable
    value when the inherited one would break terminal rendering. Explicit
    non-dumb ``TERM`` values from the operator are preserved verbatim. See
    issue #150.
    """
    env = os.environ.copy()
    if env.get("TERM", "") in _UNUSABLE_TERM_VALUES:
        env["TERM"] = _DEFAULT_PTY_TERM
    return env


app = FastAPI(
    title="CLI Agent Orchestrator",
    description="Simplified CLI Agent Orchestrator API",
    version=SERVER_VERSION,
    lifespan=lifespan,
)

# Methods whose request could change server state. The Origin check only
# guards these — GET/HEAD/OPTIONS stay open (reads leak nothing stateful, and
# OPTIONS preflights must reach CORSMiddleware unchanged).
_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class OriginCheckMiddleware:
    """Reject state-changing HTTP requests with a disallowed ``Origin``.

    CSRF / CWE-352 guard for the default-unauthenticated surface. Browsers
    attach an ``Origin`` header on every cross-site state-changing request
    (fetch, XHR, and form POST alike — the simple-request paths CORS can't
    preflight-block), while non-browser clients (curl, ``requests``, MCP, the
    ``cao`` CLI) send none, so a present-but-untrusted ``Origin`` is exactly
    the browser-only signal this rejects. Reads and OPTIONS preflights always
    pass through. Registered FIRST so it runs inside ``TrustedHostMiddleware``:
    Host is validated against ``ALLOWED_HOSTS`` on the same scope before the
    same-origin branch below can trust it (see ``is_http_origin_allowed``).
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope["method"] in _STATE_CHANGING_METHODS:
            headers = {
                name.decode("latin-1").lower(): value.decode("latin-1")
                for name, value in scope.get("headers", [])
            }
            origin = headers.get("origin")
            if origin and not is_http_origin_allowed(
                origin, headers.get("host"), scope.get("scheme")
            ):
                logger.warning(
                    "Rejected cross-origin %s request: disallowed Origin %r",
                    scope["method"],
                    origin,
                )
                response = JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"detail": "Cross-origin request blocked"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


# Security: CSRF / Cross-Origin Request Forgery (CWE-352). See the middleware
# docstring; the guard must sit INSIDE TrustedHostMiddleware's Host validation
# (add_middleware stacks last-added outermost), hence it is registered first.
app.add_middleware(OriginCheckMiddleware)

# Security: DNS Rebinding Protection
# Validate Host header to prevent DNS rebinding attacks (CVE mitigation)
# Only allow requests with localhost Host headers
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=ALLOWED_HOSTS,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # X-Server-Time is not CORS-safelisted, so a browser on another origin
    # (the Vite dev server, a configured deployment) cannot read it unless it
    # is exposed here; without this the clock-skew correction it exists for
    # silently never happens for exactly those clients.
    expose_headers=["X-Server-Time"],
)


@app.middleware("http")
async def add_server_time_header(request: Request, call_next):
    """Stamp handled responses with the server's wall clock as ``X-Server-Time``.

    Browser clients render relative times ("2 minutes ago") from server
    timestamps, and the two clocks are not the same clock: WSL2 hosts have been
    observed hours adrift from the Windows browser next to them. One header on
    a response lets a client measure the skew once and correct for it. It
    rides the middleware stack, so an unhandled exception that never returns
    through it (Starlette's own 500) goes out without the header; that is
    harmless for an informational value and not worth a second code path.
    Offset-aware ISO-8601 so a browser in a different timezone parses it
    unambiguously (a naive string is read as browser-local time, which is the
    skew this header exists to remove). Purely informational; clients that
    ignore it are unaffected.
    """
    response = await call_next(request)
    response.headers["X-Server-Time"] = datetime.now().astimezone().isoformat()
    return response


@app.exception_handler(SettingsUnreadableError)
async def _settings_unreadable(request: Request, exc: SettingsUnreadableError) -> JSONResponse:
    """A settings write was refused because settings.json is present but unreadable.

    The writers fail closed rather than replace state they could not read
    (#737), so the honest answer is a server-side fault the operator has to
    fix on disk, not a client error. The path stays out of the body, as
    everywhere else; it is in the server log.
    """
    logger.error(f"Refused a settings write: {exc}")
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": exc.redacted_detail()},
    )


@app.exception_handler(TerminalRecordCorruptError)
async def _terminal_row_unreadable(
    conn: HTTPConnection, exc: TerminalRecordCorruptError
) -> JSONResponse:
    """A stored terminal row cannot be read, on a route with no catch-all of its own.

    Starlette calls this for ``/terminals/{id}/ws`` too, whose connection has no
    ``method``. The row is read there before accept, so the response rejects the
    handshake.
    """
    logger.error(f"{conn.scope.get('method', 'WebSocket')} {conn.url.path} failed: {exc}")
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": str(exc)},
    )


@app.exception_handler(RequestValidationError)
async def _redact_env_vars_validation_error(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Redact selected sensitive inputs from 422 bodies (U2, NFR-SEC-4).

    FastAPI's default 422 envelope echoes the offending ``input`` back to the
    caller. For ``env_vars`` violations the values are agent- or
    attacker-supplied and must never round-trip into a response body — the
    validator messages already name only the key and the rule, so the echoed
    ``input``/``ctx`` are dropped for those entries. Script-start working_directory
    field errors use the same redaction; validation and fixed messages remain unchanged.
    Other fields keep FastAPI's stock shape.
    """
    errors = []
    for err in exc.errors():
        # Field-validator errors anchor at ("body", "env_vars"); model-validator
        # errors anchor at ("body",) with the WHOLE body echoed as input — both
        # shapes can carry env_vars values, so both are redacted.
        echoes_env_vars = "env_vars" in err.get("loc", ()) or (
            isinstance(err.get("input"), dict) and "env_vars" in err["input"]
        )
        echoes_working_directory = getattr(request.scope.get("route"), "path", None) in {
            "/workflows/runs",
            "/workflows/runs:submit",
        } and tuple(err.get("loc", ())) == ("body", "working_directory")
        if echoes_env_vars or echoes_working_directory:
            err = {k: v for k, v in err.items() if k not in ("input", "ctx")}
        errors.append(err)
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})


@app.get("/.well-known/oauth-protected-resource")
async def oauth_protected_resource_metadata():
    """RFC 9728 Protected Resource Metadata.

    Advertises the resource audience, the authorization server(s), the supported
    scopes (``cao:read``/``cao:write``/``cao:admin``), and the supported bearer
    methods so OAuth clients can discover how to obtain access. Returns HTTP 404
    when no IdP is configured: default-off keeps its previous response
    byte-for-byte (status and detail), and local-token mode
    (``CAO_AUTH_LOCAL_TOKEN`` alone) answers 404 with a detail naming what is
    missing, since there is no authorization server to advertise.
    """
    if not is_idp_configured():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                "auth disabled"
                if not is_auth_enabled()
                else "no OAuth authorization server configured"
            ),
        )

    audience = (
        os.getenv("CAO_AUTH_AUDIENCE", "").strip()
        or os.getenv("AUTH0_AUDIENCE", "").strip()
        or API_BASE_URL
    )
    return {
        "resource": audience,
        "authorization_servers": get_authorization_servers(),
        "scopes_supported": SCOPES_SUPPORTED,
        "bearer_methods_supported": ["header"],
    }


@app.get("/health")
async def health_check():
    import shutil

    from cli_agent_orchestrator.backends.herdr_app_backend import HerdrAppBackend
    from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

    def _probe(binary: str) -> str:
        return "ok" if shutil.which(binary) else "unavailable"

    from cli_agent_orchestrator.services.settings_service import get_server_settings

    backend = get_backend()
    if isinstance(backend, HerdrAppBackend):
        backend_name = "herdr-app"
    elif isinstance(backend, HerdrBackend):
        backend_name = "herdr"
    else:
        backend_name = "tmux"

    # The installed package version, so a client (the web UI's server card) can
    # show what it is talking to without a shell. Same source as `cao --version`.
    from importlib.metadata import PackageNotFoundError, version

    try:
        server_version = version("cli-agent-orchestrator")
    except PackageNotFoundError:
        server_version = "unknown"

    return {
        "status": "ok",
        "service": "cli-agent-orchestrator",
        "version": server_version,
        "terminal_backend": backend_name,
        # Capabilities a peer node can rely on. ``delegation_ceiling``: this
        # node bounds created terminals by the caller's delegation ceiling and
        # honours ``caller_ceiling`` on POST /sessions and /terminals/run-step;
        # a client placing work here with target_host checks for it first.
        "features": [delegation.REMOTE_FEATURE],
        # The init budget THIS server applies (issue #710). Clients size their
        # wait for a synchronous create from their own settings, so an operator
        # can compare the two here when the client runs with a different
        # environment or on another host.
        "provider_init_timeout": int(get_server_settings()["provider_init_timeout"]),
        # The operator's name for this server (CAO_INSTANCE_LABEL), so the web UI
        # can say which server it is talking to. Read per request: display only.
        "instance_label": os.environ.get(INSTANCE_LABEL_ENV, "").strip() or None,
        "components": {
            "cao": "ok",
            "herdr": _probe("herdr"),
            "herdr-core": (
                "ok" if (shutil.which("hc") or shutil.which("herdr-core")) else "unavailable"
            ),
            "claude": _probe("claude"),
        },
    }


def _mcp_apps_enabled() -> bool:
    """Whether the MCP Apps HTTP surface (event stream + widget) is enabled.

    Reads ``apps.enabled`` via ConfigService (``CAO_MCP_APPS_ENABLED`` env var
    or ``settings.json``), mirroring the gate used by the ``mcp_apps`` plugin,
    ``app_tools``, ``sep2133`` and the ``event_log_publisher`` observer so the
    whole surface is consistently default-off.
    """

    return bool(ConfigService.get("apps.enabled", default=False))


def _require_mcp_apps_enabled() -> None:
    """Raise 404 when the MCP Apps surface is disabled (default-off).

    The ``/events`` SSE stream and ``/events/history`` replay expose fleet
    metadata (terminal ids, session names, routing/launch/kill topology), so
    they must not be reachable unless an operator opts in via
    ``CAO_MCP_APPS_ENABLED`` — matching the default-off posture of the rest of
    the surface (tools, resources, widget, capability advertisement).
    """

    if not _mcp_apps_enabled():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="MCP Apps surface disabled"
        )


def _agui_enabled() -> bool:
    """Whether the AG-UI SSE surface (``/agui/v1/stream``, ``emit_ui``) is enabled.

    Two enablement paths, both deliberate (documented in docs/agui.md):

    * ``CAO_AGUI_ENABLED`` — the dedicated flag, so AG-UI can be turned on
      independently of the MCP Apps iframe surface.
    * ``CAO_MCP_APPS_ENABLED`` (via ``_mcp_apps_enabled()``) — the pre-existing
      MCP Apps flag also enables AG-UI, because the two surfaces are read-outs
      of the same in-process event source (``EventLogPublisher`` → ``SseBus``)
      with the same privacy boundary; an operator who exposed that data to the
      iframe has already made the disclosure decision AG-UI relies on.

    With neither flag set the surface is absent (404s) and the server is
    byte-identical to a build without this feature.
    """

    if os.environ.get("CAO_AGUI_ENABLED", "").strip().lower() in ("1", "true", "yes"):
        return True
    # Shared with the EventLogPublisher observer so the route and the publisher
    # that feeds it can never disagree about whether the surface is live.
    from cli_agent_orchestrator.services.agui_enablement import agui_surface_enabled

    return agui_surface_enabled()


def _require_agui_enabled() -> None:
    """Raise 404 when the AG-UI surface is disabled (default-off)."""

    if not _agui_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="AG-UI surface disabled")


@app.get("/events")
async def events_stream(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
):
    """Stream live, normalized fleet events to the iframe as Server-Sent Events.

    Events come from the in-process ``SseBus`` (fed by the ``EventLogPublisher``
    plugin). The bus is drop-on-slow with a bounded per-subscriber queue, so one
    stalled iframe never applies back-pressure to the orchestration core; gaps are
    backfilled by the client via ``/events/history`` / ``cao_fetch_history``.

    Default-off: returns 404 unless ``CAO_MCP_APPS_ENABLED`` is set, so the fleet
    event timeline (terminal ids, session names, routing/topology metadata) is
    never exposed when the surface is disabled. When auth is enabled, any of
    ``cao:read`` / ``cao:write`` / ``cao:admin`` is required (read is the floor).
    """
    _require_mcp_apps_enabled()

    from fastapi.responses import StreamingResponse

    from cli_agent_orchestrator.services.sse_bus import get_bus

    async def event_generator():
        async for event in get_bus().subscribe():
            yield f"data: {json.dumps(event)}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/journal")
def journal(
    after: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=100, ge=1, le=500),
    kind: Optional[str] = None,
    subject_type: Optional[str] = None,
    subject_id: Optional[str] = None,
    correlation_id: Optional[str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict[str, Any]:
    """Read the durable metadata-only event timeline in ascending sequence order."""
    from cli_agent_orchestrator.services.event_store import read

    try:
        return read(
            after=after,
            limit=limit,
            kinds=[kind] if kind else None,
            subject_type=subject_type,
            subject_id=subject_id,
            correlation_id=correlation_id,
            since=since,
            until=until,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/needs-you")
async def needs_you(
    request: Request,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict[str, Any]:
    """List what is waiting for a person, oldest first (issue #1669).

    Metadata only. A client must skip a ``kind`` it doesn't know: kinds can be added.

    Three kinds are always on. ``worker_question``: a terminal whose cached status (the
    status monitor's last reading, never a re-detection; on Herdr and Herdr app the newest
    ``launch_status_events`` row of its current launch) is ``waiting_user_answer``, with
    ``waiting_since`` from ``launch_status_events`` (``null`` when no time was recorded).
    ``plan_approval``: a refused script plan that has no approval yet, with its ``workflow_name``
    and ``last_requested_at``. ``unconfirmed_messages``: a terminal whose inbox messages may not
    have arrived. With ``backlog.wake.needs_you_feed`` on, ``backlog_item`` and
    ``backlog_workplace`` list what waits for a person in the backlog, as ``kind``, ``id`` and
    ``waiting_since`` only, for a caller that the backlog's own read routes accept. No prompt,
    answer, input or plan is ever returned.

    There is no limit and no paging. An unreadable store is a 503, never a shorter list. Read
    scope, like ``GET /journal``.
    """
    from cli_agent_orchestrator.services import needs_you as needs_you_service

    try:
        # The backlog answers with its rows' source, or with None for a caller its own reads refuse.
        backlog = getattr(request.app.state, "backlog_needs_you", None)
        source = backlog(request) if backlog is not None else None
        items = await asyncio.to_thread(needs_you_service.collect, source)
    except needs_you_service.NeedsYouUnavailable as exc:
        logger.warning("GET /needs-you could not read a source: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The needs-you list could not be read; try again.",
        ) from exc
    return {"items": items}


@app.get("/events/history")
async def events_history(
    limit: int = Query(default=RING_CAPACITY, ge=0, le=RING_CAPACITY),
    since: Optional[str] = None,
    kinds: Optional[str] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Replay recent fleet events from the ring buffer (JSON, newest-last).

    Events are already normalized to the six-primitive vocabulary at append time.
    ``kinds`` is an optional comma-separated filter; ``since`` is an ISO-8601
    timestamp lower bound (exclusive).

    Input hardening: ``limit`` is clamped to ``[0, RING_CAPACITY]`` (the buffer is
    bounded anyway, so a larger value can never return more) and each ``kinds``
    token is validated against the closed event vocabulary — an unknown kind is
    rejected with 400 rather than silently matching nothing.

    Default-off: returns 404 unless ``CAO_MCP_APPS_ENABLED`` is set; when auth is
    enabled, any of ``cao:read`` / ``cao:write`` / ``cao:admin`` is required.
    """
    _require_mcp_apps_enabled()

    from cli_agent_orchestrator.services.event_log_service import get_event_log

    kinds_filter = [k.strip() for k in kinds.split(",") if k.strip()] if kinds else None
    if kinds_filter:
        invalid = [k for k in kinds_filter if k not in EVENT_KINDS]
        if invalid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Invalid event kind(s): {', '.join(invalid)}. "
                    f"Valid kinds: {', '.join(EVENT_KINDS)}"
                ),
            )
    events = get_event_log().history(limit=limit, since=since, kinds=kinds_filter)
    return {"events": events}


async def _with_keepalive(events: Any, interval: float) -> Any:
    """Yield items from ``events``, and ``None`` after each ``interval`` idle seconds.

    The pending read is shielded across the timeout, as on the run plane, so a
    keep-alive never cancels the source generator mid-step.
    """
    it = events.__aiter__()
    pending: Optional["asyncio.Future[Any]"] = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(it.__anext__())
            try:
                item = await asyncio.wait_for(asyncio.shield(pending), timeout=interval)
            except asyncio.TimeoutError:
                yield None
                continue
            except StopAsyncIteration:
                pending = None
                return
            pending = None
            yield item
    finally:
        if pending is not None:
            pending.cancel()


# ``?framing=`` values the ambient stream accepts. ``cao-legacy`` is the pre-1.0
# framing, deprecated and kept unchanged (#1193 mode ``off``) except that the terminal rows
# of its fleet snapshot gain ``runner_id`` and a live ``status``.
AGUI_FRAMING_LEGACY = "cao-legacy"
AGUI_STREAM_FRAMINGS = frozenset({AGUI_FRAMING_LEGACY})
# RFC 9745 section 2.1: Deprecation is an Item Structured Header Field whose value
# is a Date (RFC 9651 section 3.3.7, "@" + integer seconds since the epoch).
# 1793750400 = 2026-11-04T00:00:00Z, when the legacy framing was deprecated.
_AGUI_LEGACY_DEPRECATED_AT = 1793750400
_AGUI_LEGACY_DEPRECATION_LINK = (
    "<https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/agui.md#legacy-framing>"
    '; rel="deprecation"; type="text/html"'
)
_AGUI_SUB_FRAME_ID_RE = re.compile(r"^([^.]+)\.(\d+)$")
_AGUI_THREAD_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_AGUI_THREAD_ID_ERROR = "Invalid threadId: 1-128 characters of A-Z a-z 0-9 . _ : -"


def _agui_legacy_framing_headers() -> Dict[str, str]:
    return {
        "Deprecation": f"@{_AGUI_LEGACY_DEPRECATED_AT}",
        "Link": _AGUI_LEGACY_DEPRECATION_LINK,
    }


# --- AG-UI fleet snapshot ---------------------------------------------------------------

#: How long a scan of the installed agent profiles is reused. The snapshot is recomputed on
#: every bus event, and a scan walks several directories, so it must not run per event.
_AGUI_PROFILE_CATALOG_TTL_SECONDS = 30.0
_agui_profile_catalog_cache: Optional[Tuple[float, List[Dict]]] = None


def _reset_agui_profile_catalog_cache() -> None:
    """Forget the cached catalog (tests)."""
    global _agui_profile_catalog_cache
    _agui_profile_catalog_cache = None


def _agui_profile_catalog() -> List[Dict]:
    """The read-only profile catalog for the AG-UI snapshot, scanned at most once per TTL.

    Failure-isolated like the rest of the snapshot: a scan error yields an empty catalog
    (and is cached for the TTL, so a broken directory is not rescanned per event).

    The scan runs inline on the event loop, at most once per TTL, the same pattern as the
    ``list_sessions`` / terminal listing the snapshot already does there.
    """
    global _agui_profile_catalog_cache
    now = time.monotonic()
    cached = _agui_profile_catalog_cache
    if cached is not None and now - cached[0] < _AGUI_PROFILE_CATALOG_TTL_SECONDS:
        return [dict(entry) for entry in cached[1]]
    from cli_agent_orchestrator.services.ui_state_service import build_profile_catalog

    try:
        from cli_agent_orchestrator.utils import agent_profiles

        catalog = build_profile_catalog(agent_profiles.list_agent_profiles())
    except Exception:
        logger.debug("agui_stream: profile catalog scan failed", exc_info=True)
        catalog = []
    _agui_profile_catalog_cache = (now, catalog)
    return [dict(entry) for entry in catalog]


def _agui_fleet_snapshot(scopes: List[str], *, profiles: bool = True) -> Dict:
    """Build the current fleet ``DashboardSnapshot`` for every AG-UI route.

    The one place the three AG-UI routes (``GET`` and ``POST /agui/v1/stream`` and
    ``POST /agui/v1/run``) build their snapshot, so they cannot diverge. The two ambient
    stream routes carry the read-only ``profiles`` catalog, which the MCP Apps snapshot
    does not. The run plane's one-shot hydrate (``profiles=False``) leaves it out: it
    serves approvals, not the fleet view, so it never pays for a profile scan and its
    recorded shape does not depend on what happens to be installed.

    Failure-isolated: ``list_sessions`` already returns ``[]`` on error, and a terminal
    listing that fails is skipped, so an unavailable tmux/herdr backend degrades to a
    smaller snapshot rather than tearing down the stream.
    """
    from cli_agent_orchestrator.services import session_service
    from cli_agent_orchestrator.services.ui_state_service import build_dashboard_snapshot

    sessions = session_service.list_sessions()
    terminals: List[Dict] = []
    for sess in sessions:
        try:
            terminals.extend(
                session_service.list_current_session_terminals(sess["id"], backend_exists=True)
            )
        except Exception:
            logger.debug("agui_stream: terminal listing failed for %s", sess.get("id"))
    from cli_agent_orchestrator.services.terminal_service import with_live_status

    # The terminals table has no status column; add the monitor's in-memory reading.
    snapshot = build_dashboard_snapshot(sessions, with_live_status(terminals), scopes)
    if profiles:
        snapshot["profiles"] = _agui_profile_catalog()
        # The host view follows the SAME flag as the catalog, so the three call sites
        # cannot diverge. Numbers only; ``[]`` means "not reported".
        from cli_agent_orchestrator.services.host_resources import sample_host

        snapshot["host"] = sample_host()
    return snapshot


def _agui_sdk_missing_response() -> JSONResponse:
    """Return HTTP 501 with the ``[agui]`` install hint when ``ag-ui-protocol`` is absent."""
    return JSONResponse(
        status_code=501,
        content={
            "detail": (
                "ag-ui-protocol is not installed. "
                "Install with: pip install cli-agent-orchestrator[agui]"
            )
        },
    )


def _agui_ambient_response(
    *,
    thread_id: str,
    run_id: str,
    since: Optional[str],
    last_event_id: Optional[str],
    fleet_snapshot: Any,
    accept: Optional[str],
    max_seconds: Optional[float],
    state_baseline_known: bool,
) -> Any:
    """The AG-UI 1.0 conformant ambient run, shared by GET and POST /agui/v1/stream."""
    from ag_ui.encoder import EventEncoder
    from fastapi.responses import StreamingResponse

    from cli_agent_orchestrator.clients import database as _db
    from cli_agent_orchestrator.clients.database import get_session_incarnation
    from cli_agent_orchestrator.services.agui import run_plane
    from cli_agent_orchestrator.services.agui.ambient_run import AmbientRun, ambient_stream
    from cli_agent_orchestrator.services.event_log_service import get_event_log
    from cli_agent_orchestrator.services.sse_bus import get_bus
    from cli_agent_orchestrator.services.ui_state_service import diff_snapshot

    encoder = EventEncoder(accept=accept or "text/event-stream")
    content_type = encoder.get_content_type()
    is_sse = content_type == "text/event-stream"

    def encode(sse_id: Optional[str], event: Any) -> Any:
        frame = encoder.encode(event)
        if is_sse and sse_id is not None:
            return f"id: {sse_id}\n{frame}"
        return frame

    def replay() -> List[Dict[str, Any]]:
        # A CAO extension (docs/agui.md): choose which buffered records this NEW run
        # narrates first. Failure-isolated, as on the legacy path.
        try:
            if since:
                return list(get_event_log().history(since=since))
            if last_event_id:
                log = get_event_log()
                # `<record id>.<n>` names a frame the conformant stream synthesized
                # before that record's own frame (record ids are uuid4, never
                # dotted). The client saw only part of the record, so the new run
                # replays the record whole rather than everything or what follows.
                sub = _AGUI_SUB_FRAME_ID_RE.match(last_event_id)
                if sub:
                    fresh = list(log.history())
                    for i, record in enumerate(fresh):
                        if str(record.get("id")) == sub.group(1):
                            return fresh[i:]
                return list(log.after_id(last_event_id))
        except Exception:
            logger.warning("agui_stream: history replay failed", exc_info=True)
        return []

    async def generator() -> Any:
        bus = get_bus()
        # Register before the replay and the snapshot, so nothing published in
        # between is lost (the same seam the legacy path uses).
        sub = bus.register(overflow_close=True)
        run = AmbientRun(
            thread_id,
            run_id,
            incarnation_of=get_session_incarnation,
            state_baseline_known=state_baseline_known,
            since=since,
            terminal_known=lambda terminal_id: _db.terminal_exists(terminal_id),
            terminal_label=lambda terminal_id: _db.get_terminal_label(terminal_id),
            # A reconnect replays from its cursor, so a call made before it is not in
            # the replay; the whole ring lets the run close that call (#1292).
            call_history=lambda: get_event_log().history(),
        )
        try:
            async for frame in ambient_stream(
                run=run,
                encode=encode,
                is_sse=is_sse,
                replay=replay(),
                fleet_snapshot=fleet_snapshot,
                diff=diff_snapshot,
                bus=bus,
                sub=sub,
                keepalive_seconds=run_plane.RUN_PLANE_HEARTBEAT_SECONDS,
                max_seconds=max_seconds,
            ):
                yield frame
        finally:
            bus.unregister(sub)

    return StreamingResponse(generator(), media_type=content_type)


@app.get("/agui/v1/stream")
async def agui_stream(
    since: Optional[str] = Query(
        default=None,
        description=(
            "ISO-8601 lower bound. When set, buffered events after this "
            "timestamp are replayed (as AG-UI frames) before the live stream; "
            "clients dedupe by event id."
        ),
    ),
    framing: Optional[str] = Query(
        default=None,
        description=(
            "Wire framing. ``cao-legacy`` selects the pre-1.0 framing (named SSE "
            "events, snake_case fields), which is deprecated and otherwise unchanged; "
            "its terminal rows gain runner_id and a live status."
        ),
    ),
    thread_id: Optional[str] = Query(
        default=None,
        alias="threadId",
        description="The application's thread id for this connection's run (1-128 of A-Z a-z 0-9 . _ : -).",
    ),
    max_seconds: Optional[int] = Query(
        default=None,
        alias="maxSeconds",
        ge=1,
        le=3600,
        description=(
            "End the run after this many seconds with the cancelled outcome (a limit "
            "the producer enforces). Ignored with framing=cao-legacy."
        ),
    ),
    access_token: Optional[str] = Query(
        default=None,
        description=(
            "JWT for auth-enabled mode. Native EventSource cannot set an "
            "Authorization header, so the token travels as this query parameter."
        ),
    ),
    last_event_id: Optional[str] = Header(
        default=None,
        alias="Last-Event-ID",
        description=(
            "Native EventSource reconnect cursor. When set (and ``?since=`` is "
            "not), buffered events after this event id are replayed before the "
            "live stream, so no event is lost across a reconnect. ``?since=`` "
            "takes precedence when both are supplied."
        ),
    ),
):
    """Stream the fleet as one AG-UI 1.0 run (Server-Sent Events).

    The ``EventSource`` convenience for ``POST /agui/v1/stream`` (the AG-UI
    binding). It shares the exact same source as ``/events``, the in-process
    ``SseBus`` fed by the ``EventLogPublisher``, and narrates each normalized
    record as conformant AG-UI events (``services/agui/ambient_run.py``):
    ``RUN_STARTED`` first, sessions and terminals as ``SUBAGENT_*``
    invocations, delegations as tool calls, generative UI as ``CUSTOM``
    ``cao.generative_ui``, and a ``RUN_FINISHED`` cancelled or ``RUN_ERROR``
    close. Frames are ``data:``-only with ``type`` in the JSON; record frames
    carry an ``id:`` cursor. Message bodies are never carried (the ring buffer
    stores metadata only and the mapping redacts by construction).

    ``?framing=cao-legacy`` serves the deprecated pre-1.0 wire (named ``event:`` frames
    via ``agui_stream.to_agui_event``; unchanged except that the terminal rows of its
    fleet snapshot gain ``runner_id`` and a live ``status``), with
    ``Deprecation`` and ``Link`` headers. ``since`` / ``Last-Event-ID`` replay is
    a CAO extension that chooses which buffered records the new run narrates
    first (``docs/agui.md#replay``).

    Default-off: returns 404 unless the AG-UI surface is enabled via
    ``CAO_AGUI_ENABLED`` (or the MCP Apps surface is on). When auth is enabled,
    a ``cao:read``-bearing JWT must be supplied via ``?access_token=`` (native
    EventSource cannot send Authorization headers). Returns 501 for non-legacy
    framing when the ``ag-ui-protocol`` package is not installed (the
    ``[agui]`` optional extra was not included at install time);
    ``?framing=cao-legacy`` continues to work without the extra.
    """
    _require_agui_enabled()

    # Auth: query-parameter token (EventSource can't set headers). Default-off
    # (no AUTH0_DOMAIN / CAO_AUTH_JWKS_URI / CAO_AUTH_LOCAL_TOKEN) grants the
    # full scope set.
    if is_auth_enabled():
        if not access_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="access_token query parameter required when auth is enabled",
            )
        try:
            scopes = extract_scopes_from_token(access_token)
        except HTTPException:
            raise
        except Exception:
            # PyJWTError subclasses (malformed/expired/bad signature) or a JWKS
            # fetch failure. Fails closed either way; map to a clean 401 instead
            # of an opaque 500 so auth telemetry stays trustworthy.
            logger.info("agui_stream: token validation failed", exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid or expired access_token",
            )
        if not any(s in scopes for s in (SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="insufficient scope (cao:read required)",
            )
    else:
        scopes = [SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN]

    # Validate ?since= as ISO-8601 before streaming starts (L1 Cleanup B).
    # A malformed value must produce HTTP 400 immediately rather than being
    # swallowed inside the failure-isolated replay block.
    if since:
        try:
            # Python 3.10 fromisoformat() does not handle trailing 'Z';
            # normalize it to '+00:00' for cross-version compatibility.
            _since_normalized = since.replace("Z", "+00:00") if since.endswith("Z") else since
            datetime.fromisoformat(_since_normalized)
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid ISO-8601 timestamp for 'since': {since!r}",
            )

    # Validate ?framing= and ?threadId= at the boundary, before any stream starts.
    if framing is not None and framing not in AGUI_STREAM_FRAMINGS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown framing {framing!r}; supported: {sorted(AGUI_STREAM_FRAMINGS)}",
        )
    if thread_id is not None and not _AGUI_THREAD_ID_RE.fullmatch(thread_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_AGUI_THREAD_ID_ERROR)

    from fastapi.responses import StreamingResponse

    from cli_agent_orchestrator.services.agui.lifecycle_tracker import ToolCallLifecycleTracker
    from cli_agent_orchestrator.services.agui_stream import (
        state_delta_frame,
        state_snapshot_frame,
        to_agui_event,
    )
    from cli_agent_orchestrator.services.event_log_service import get_event_log
    from cli_agent_orchestrator.services.sse_bus import get_bus

    def _fleet_snapshot() -> Dict:
        # The deprecated legacy wire keeps its schema but its terminal rows gain
        # ``runner_id`` and carry a live (non-null) ``status``; it never gains the catalog
        # or the host entry.
        return _agui_fleet_snapshot(list(scopes), profiles=framing != AGUI_FRAMING_LEGACY)

    if framing != AGUI_FRAMING_LEGACY:
        from cli_agent_orchestrator.services.agui.run_plane import AG_UI_AVAILABLE

        if not AG_UI_AVAILABLE:
            return _agui_sdk_missing_response()

        import uuid

        from cli_agent_orchestrator.services.agui.ambient_run import DEFAULT_THREAD_ID

        return _agui_ambient_response(
            thread_id=thread_id or DEFAULT_THREAD_ID,
            run_id=str(uuid.uuid4()),
            since=since,
            last_event_id=last_event_id,
            fleet_snapshot=_fleet_snapshot,
            accept="text/event-stream",
            max_seconds=max_seconds,
            state_baseline_known=True,
        )

    def _sse(event_id: Optional[str], agui_type: str, data: Dict) -> str:
        """Format one SSE frame, with an ``id:`` cursor when the event has one."""

        prefix = f"id: {event_id}\n" if event_id is not None else ""
        return f"{prefix}event: {agui_type}\ndata: {json.dumps(data)}\n\n"

    def _sse_frames(event_id: Optional[str], frames: List[Tuple[str, Dict]]) -> List[str]:
        """Format the (possibly multiple) SSE frames produced by one record.

        A single event-log record can expand into more than one AG-UI frame
        (e.g. a primary frame plus a synthesized ``TOOL_CALL_END``/``RESULT``).
        Emitting them all under the same SSE ``id:`` (the record id) makes it
        impossible for clients to dedupe/process the later frames and breaks
        reconnects: a client that dropped mid-record and reconnects with
        ``Last-Event-ID=<rid>`` would never receive the frames that shared it.

        So we give the intermediate frames unique derived ids (``<rid>.<i>``)
        and keep the canonical record id on the *last* frame. A normal
        end-of-record reconnect therefore still sends a real event-log id and
        resumes precisely via ``after_id``; a mid-record drop reconnects with a
        derived id that ``after_id`` won't find, which safely replays every
        fresh record (the client dedupes) rather than silently skipping frames.
        Single-frame records are unchanged -- they keep the bare record id.
        """

        last = len(frames) - 1
        out: List[str] = []
        for i, (ftype, fdata) in enumerate(frames):
            if event_id is None:
                frame_id: Optional[str] = None
            elif i == last:
                frame_id = event_id
            else:
                frame_id = f"{event_id}.{i}"
            out.append(_sse(frame_id, ftype, fdata))
        return out

    async def event_generator():
        # Register the live subscription BEFORE replaying history / taking the
        # snapshot, so an event published during the replay->live handoff is
        # buffered in this queue rather than lost. The small replay/live overlap
        # is de-duplicated by event id below, so a ``?since=`` reconnect resumes
        # with neither a gap nor a duplicate. The queue is metadata-only, same
        # as the live path.
        bus = get_bus()
        # Opt into overflow-as-gap-signal: if this subscriber's bounded queue
        # fills, the drain loop closes the stream (instead of silently dropping
        # events on an open connection) so the client reconnects with
        # Last-Event-ID and replays the dropped records exactly once (F2).
        sub = bus.register(overflow_close=True)
        tracker = ToolCallLifecycleTracker()
        try:
            replayed_ids: set = set()

            # Optional replay. Precedence: an explicit ``?since=`` timestamp wins;
            # otherwise a native-EventSource ``Last-Event-ID`` reconnect replays
            # the records buffered after that id. Either way, re-emit the
            # buffered history as AG-UI frames and remember the ids so the live
            # drain skips the overlap. Failure-isolated: a log hiccup logs and
            # falls through to the live stream rather than 500-ing.
            try:
                replay_records = None
                if since:
                    replay_records = get_event_log().history(since=since)
                elif last_event_id:
                    replay_records = get_event_log().after_id(last_event_id)
                if replay_records is not None:
                    for record in replay_records:
                        rid = record.get("id")
                        if rid is not None:
                            replayed_ids.add(rid)
                        rtype, rdata = to_agui_event(record)
                        for frame in _sse_frames(rid, list(tracker.feed(record, (rtype, rdata)))):
                            yield frame
            except Exception:
                logger.warning("agui_stream: history replay failed", exc_info=True)

            # AG-UI shared-state: emit a full STATE_SNAPSHOT on connect so any
            # client hydrates its projection, then keep it current with minimal
            # RFC-6902 STATE_DELTA patches after each fleet event.
            prev_snapshot: Optional[Dict] = None
            try:
                prev_snapshot = _fleet_snapshot()
                agui_type, data = state_snapshot_frame(prev_snapshot)
                yield _sse(None, agui_type, data)
            except Exception:
                logger.warning("agui_stream: initial STATE_SNAPSHOT failed", exc_info=True)

            # Drain the subscriber registered above (buffered handoff events
            # first, then live), via the bus's drain seam so a fake can terminate
            # the stream cleanly in tests. On overflow the drain closes so the
            # client reconnects (F2); cancellation on client disconnect
            # propagates through the ``finally`` that unregisters the subscriber.
            # An idle fleet sends nothing, so emit the run plane's SSE comment
            # keep-alive on the same interval; otherwise a proxy with a read
            # timeout (CloudFront defaults to 30s) closes the stream.
            from cli_agent_orchestrator.services.agui import run_plane
            from cli_agent_orchestrator.services.agui.ambient_run import until_stop

            # A server stop ends the drain as if its source had ended, so this
            # stream does not hold uvicorn's shutdown (review note 2).
            async for event in _with_keepalive(
                until_stop(bus.drain(sub)), run_plane.RUN_PLANE_HEARTBEAT_SECONDS
            ):
                if event is None:
                    yield ":keep-alive\n\n"
                    continue
                rid = event.get("id")
                # Skip the replay/live overlap so a reconnecting client that
                # passed ``?since=`` never sees an event twice.
                if rid is not None and rid in replayed_ids:
                    replayed_ids.discard(rid)
                    continue
                agui_type, data = to_agui_event(event)
                for frame in _sse_frames(rid, list(tracker.feed(event, (agui_type, data)))):
                    yield frame

                # Recompute the fleet snapshot and emit a STATE_DELTA when it
                # moved. NB: recomputes on every event; a debounce/cache is a
                # natural follow-up for high event rates (this is the opt-in L2
                # dashboard surface, not the orchestration hot path).
                try:
                    curr = _fleet_snapshot()
                    if prev_snapshot is not None:
                        delta = state_delta_frame(prev_snapshot, curr)
                        if delta is not None:
                            dtype, ddata = delta
                            yield _sse(None, dtype, ddata)
                    prev_snapshot = curr
                except Exception:
                    logger.warning("agui_stream: STATE_DELTA computation failed", exc_info=True)

            # Session end: synthesize closers for any remaining open tool calls.
            for ftype, fdata in tracker.close_all():
                yield _sse(None, ftype, fdata)
        finally:
            bus.unregister(sub)

    headers: Dict[str, str] = {}
    if framing == AGUI_FRAMING_LEGACY:
        logger.warning(
            "agui_stream: a client requested the deprecated ?framing=%s; see docs/agui.md#legacy-framing",
            AGUI_FRAMING_LEGACY,
        )
        headers = _agui_legacy_framing_headers()
    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=headers)


def _agui_parse_protocol_version(value: Any) -> Optional[Tuple[int, int]]:
    """``"MAJOR.MINOR"`` to a tuple, or ``None`` when it cannot be interpreted.

    Only the published identifier form counts (versioning#version-negotiation):
    ``"2"``, ``"2.0.0"`` and ``"draft"`` are uninterpretable, so the caller serves
    them with a warning rather than refusing them. Each part is bounded to 9
    digits, so an overlong number is uninterpretable too instead of reaching
    ``int()``'s digit limit.
    """
    if not isinstance(value, str):
        return None
    m = re.fullmatch(r"([0-9]{1,9})\.([0-9]{1,9})", value)
    return (int(m.group(1)), int(m.group(2))) if m else None


@app.post("/agui/v1/stream")
async def agui_stream_post(
    request: Request,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
):
    """The ambient fleet run over AG-UI's HTTP+SSE binding (POST a ``RunAgentInput``).

    The same conformant run as ``GET /agui/v1/stream``, but delivered the way the
    binding contract requires: the request carries the ``RunAgentInput`` that opens
    the exchange, so a stock ``HttpAgent`` can consume it.

    - ``threadId`` and ``runId`` come from the input; ``RUN_STARTED`` echoes them.
    - ``protocolVersion`` is read. A different major version is refused with 400
      before the stream; a newer minor, or a value that cannot be interpreted, is
      served with a warning (versioning#version-negotiation).
    - A non-empty ``resume[]`` is refused with 400: the ambient run raises no
      interrupts, so there is nothing to answer here. Answers go to
      ``POST /agui/v1/run``.
    - ``forwardedProps.cao`` takes CAO's options: ``since`` (ISO-8601 replay bound)
      and ``maxSeconds`` (1-3600; the run then ends with the cancelled outcome).
    - ``messages``, ``tools``, ``context`` and ``state`` are accepted and not used:
      the ambient run observes the fleet.
    """
    _require_agui_enabled()

    from cli_agent_orchestrator.services.agui.run_plane import AG_UI_AVAILABLE

    if not AG_UI_AVAILABLE:
        return _agui_sdk_missing_response()

    try:
        body = await request.json()
    except ValueError as e:
        raise RequestValidationError(
            [
                {
                    "type": "json_invalid",
                    "loc": ("body",),
                    "msg": "invalid JSON body",
                    "ctx": {"error": str(e)},
                }
            ]
        )

    from cli_agent_orchestrator.services.agui.run_plane import RunAgentInput

    try:
        run_input = RunAgentInput.model_validate(body)
    except ValidationError as e:
        raise RequestValidationError(
            [{**err, "loc": ("body", *err["loc"])} for err in e.errors(include_url=False)]
        )
    # The same threadId rule and 400 as GET (review note 6).
    if not _AGUI_THREAD_ID_RE.fullmatch(run_input.thread_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_AGUI_THREAD_ID_ERROR)

    raw_version = body.get("protocolVersion") if isinstance(body, dict) else None
    if raw_version is not None:
        parsed = _agui_parse_protocol_version(raw_version)
        if parsed is None:
            logger.warning(
                "agui_stream: protocolVersion %.80r cannot be interpreted; serving as 1.0",
                raw_version,
            )
        elif parsed[0] != 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"protocolVersion {raw_version!r} is not supported; this server speaks 1.0",
            )
        elif parsed[1] > 0:
            logger.warning(
                "agui_stream: client declared protocolVersion %r, newer than 1.0; serving 1.0",
                raw_version,
            )

    if run_input.resume:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "resume[] is not accepted on /agui/v1/stream: the ambient run raises no "
                "interrupts. Send answers to POST /agui/v1/run."
            ),
        )

    forwarded = body.get("forwardedProps") if isinstance(body, dict) else None
    cao_opts = forwarded.get("cao") if isinstance(forwarded, dict) else None
    cao_opts = cao_opts if isinstance(cao_opts, dict) else {}
    since = cao_opts.get("since")
    if since is not None:
        try:
            text = str(since)
            datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid ISO-8601 timestamp for forwardedProps.cao.since: {since!r}",
            )
    max_seconds = cao_opts.get("maxSeconds")
    if max_seconds is not None and (
        not isinstance(max_seconds, int)
        or isinstance(max_seconds, bool)
        or not 1 <= max_seconds <= 3600
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="forwardedProps.cao.maxSeconds must be an integer from 1 to 3600",
        )

    scopes = list(_scopes)

    def _fleet_snapshot() -> Dict:
        return _agui_fleet_snapshot(scopes)

    return _agui_ambient_response(
        thread_id=run_input.thread_id,
        run_id=run_input.run_id,
        since=str(since) if since is not None else None,
        last_event_id=None,
        fleet_snapshot=_fleet_snapshot,
        accept=request.headers.get("accept"),
        max_seconds=max_seconds,
        state_baseline_known=not run_input.state,
    )


# A terminal id longer than this is not looked up: no CAO terminal id is near it.
_REFUSAL_TERMINAL_ID_MAX = 128


def _publish_ui_refusal(component: str, claimed_terminal_id: Optional[str]) -> None:
    """Publish the metadata-only refusal record for an off-list ``emit_ui`` (#1158).

    The record is built from a fixed schema (``services/agui/refusal.py``): the
    cleaned name and a fold count. The props are never read, and the body's
    ``session_name`` and any other key are ignored. The terminal is recorded only
    if CAO has a row for it, and its session is then taken from that row; the
    stream derives the subagent from the terminal. Otherwise the record is
    unattributed. It goes into the event log, so its SSE id is one a reconnect
    can resume from, and onto the bus with ``publish_lossy``, so a flood can't
    end a stream. Failure-isolated: the caller's 400 never depends on it.
    """
    from cli_agent_orchestrator.clients import database as _db
    from cli_agent_orchestrator.services.agui.refusal import (
        REFUSAL_EVENT_TYPE,
        get_refusal_limiter,
        note_ring_share,
        refusal_detail,
        refusal_name,
        ring_share_reached,
    )
    from cli_agent_orchestrator.services.event_log_service import RING_CAPACITY, get_event_log
    from cli_agent_orchestrator.services.sse_bus import get_bus

    try:
        terminal_id: Optional[str] = None
        session_name: Optional[str] = None
        if (
            claimed_terminal_id
            and len(claimed_terminal_id) <= _REFUSAL_TERMINAL_ID_MAX
            and _db.terminal_exists(claimed_terminal_id)
        ):
            terminal_id = claimed_terminal_id
            session_name = (_db.get_terminal_metadata(terminal_id) or {}).get("tmux_session")
        name = refusal_name(component)
        limiter = get_refusal_limiter()
        log = get_event_log()
        # Refusals may hold at most a tenth of the ring real events replay from, and
        # only the ones still inside the 24 h window count (the rows history() returns).
        # Past that the refusal is folded into its terminal's count, and the operator is
        # told once by a warning.
        reached = ring_share_reached(
            log.count_event_type(REFUSAL_EVENT_TYPE, within_ttl=True), RING_CAPACITY
        )
        note_ring_share(reached)
        if reached:
            limiter.fold(terminal_id)
            return
        more = limiter.decide(terminal_id, name)
        if more is None:
            return
        event = log.append("other", terminal_id, session_name, refusal_detail(name, more))
        get_bus().publish_lossy(event)
    except Exception:
        logger.warning("emit_ui: the refusal record was not published", exc_info=True)


class EmitUIRequest(BaseModel):
    """Body for POST /agui/v1/emit_ui — an agent-authored generative-UI intent."""

    component: str
    props: Dict[str, Any] = Field(default_factory=dict)
    terminal_id: Optional[str] = None
    session_name: Optional[str] = None


@app.post("/agui/v1/emit_ui")
async def agui_emit_ui(
    body: EmitUIRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Producer for agent-authored generative-UI intents (closes the AG-UI loop).

    An agent — via the ``emit_ui`` MCP tool — declares a component from the
    frozen allow-list; the intent is validated **server-side** here and
    published onto the fleet event bus, where ``agui_stream.to_agui_event`` maps
    it to a ``CUSTOM`` frame named ``cao.generative_ui`` on ``/agui/v1/stream``
    (AG-UI 1.0 defines no generative-UI event type). Off-list components
    and oversized/non-serializable props are rejected (400) so a bad intent
    never renders. For an off-list component the server also publishes a
    metadata-only refusal record (``_publish_ui_refusal``, #1158), so operators
    see the refusal. Requires ``cao:write`` when auth is enabled.
    """
    _require_agui_enabled()

    from cli_agent_orchestrator.services.agui_stream import GENERATIVE_UI_COMPONENTS
    from cli_agent_orchestrator.services.event_log_service import get_event_log
    from cli_agent_orchestrator.services.sse_bus import get_bus

    if body.component not in GENERATIVE_UI_COMPONENTS:
        _publish_ui_refusal(body.component, body.terminal_id)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unknown UI component '{body.component}'. "
                f"Allowed: {sorted(GENERATIVE_UI_COMPONENTS)}"
            ),
        )
    try:
        encoded = json.dumps(body.props)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="props must be JSON-serializable",
        )
    if len(encoded.encode("utf-8")) > 8 * 1024:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="props payload too large (>8KB)"
        )

    detail = {
        "event_type": "agent_ui",
        "ui": {"component": body.component, "props": body.props},
    }
    event = get_event_log().append("other", body.terminal_id, body.session_name, detail)
    get_bus().publish(event)
    return {"ok": True, "event_id": event.get("id"), "component": body.component}


# ---------------------------------------------------------------------------
# Interrupt resume endpoint (human-in-the-loop approval)
# ---------------------------------------------------------------------------


class ResumeInterruptRequest(BaseModel):
    decision: str = Field(..., description="One of: approve, deny, edit")
    edited_text: Optional[str] = Field(None, description="Required when decision is 'edit'")

    @field_validator("decision")
    @classmethod
    def validate_decision(cls, v: str) -> str:
        allowed = {"approve", "deny", "edit"}
        if v not in allowed:
            raise ValueError(f"decision must be one of {sorted(allowed)}")
        return v


@app.post("/agui/v1/interrupts/{interrupt_id}/resume")
async def agui_resume_interrupt(
    interrupt_id: str,
    body: ResumeInterruptRequest,
    _enabled: None = Depends(_require_agui_enabled),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Resume a pending approval interrupt with the user's decision.

    Idempotent: re-resuming an already-resolved interrupt returns the recorded
    outcome with no side effects (no keystrokes re-sent).

    Guards:
    - 404 when AG-UI surface disabled
    - 404 for unknown interrupt_id
    - 422 for invalid decision or edit validation failure
    - Requires cao:write or cao:admin when auth is enabled
    """
    from cli_agent_orchestrator.services.agui.handoff_approval import (
        ApprovalDecision,
        DeliveryError,
    )

    bridge = getattr(app.state, "approval_bridge", None)
    if bridge is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Approval bridge not initialized",
        )

    construct = bridge.construct
    interrupt = construct.get_interrupt(interrupt_id)
    if interrupt is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown interrupt: {interrupt_id}",
        )

    try:
        decision_enum = ApprovalDecision(body.decision)
    except ValueError:  # pragma: no cover - validate_decision 422s bad values first
        raise HTTPException(
            status_code=422,
            detail=f"Invalid decision: {body.decision}",
        )

    try:
        result = await construct.resume(
            interrupt_id=interrupt_id,
            decision=decision_enum,
            edited_text=body.edited_text,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=422,
            detail=str(e),
        )
    except DeliveryError as e:
        # Delivery to the terminal failed; the interrupt is left unresolved and
        # retryable. Surface a non-success status with a machine-readable
        # retryable flag rather than reporting the resolution as successful (P1).
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "message": f"Failed to deliver decision to terminal: {e}",
                "retryable": True,
            },
        )

    return {
        "ok": True,
        "interrupt_id": result.id,
        "resolved": result.resolved,
        "outcome": result.outcome,
    }


# ---------------------------------------------------------------------------
# Run plane endpoint (AG-UI stock wire dialect)
# ---------------------------------------------------------------------------


@app.post("/agui/v1/run")
async def agui_run(
    request: Request,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
):
    """Stream AG-UI stock events for a run (POST /agui/v1/run).

    Accepts a RunAgentInput body (camelCase) and streams lifecycle-legal SSE
    frames using the official ag-ui-protocol EventEncoder. Each frame is a
    ``data:`` line containing camelCase JSON with a ``type`` field.

    When ``resume[]`` is non-empty, ``cao:write`` is required (the caller is
    mutating interrupt state). Otherwise ``cao:read`` is the floor.

    After a ``resume[]`` run, ``RUN_FINISHED`` with outcome ``success`` means
    every entry that named a pending interrupt was delivered; skipped entries
    are logged and listed in ``result.skippedResume``. It does not mean the
    agent finished its work. A later
    permission prompt arrives as an interrupt on the next run.

    Returns 501 when the ``ag-ui-protocol`` package is not installed (the
    [agui] optional extra was not included at install time).
    Returns 404 when the AG-UI surface is disabled.
    Returns 404 when ``resume[]`` is non-empty and no approval bridge exists.
    Returns 422 when the body is not a valid ``RunAgentInput``.
    """
    _require_agui_enabled()

    from cli_agent_orchestrator.services.agui.run_plane import AG_UI_AVAILABLE

    if not AG_UI_AVAILABLE:
        return _agui_sdk_missing_response()

    # Parse the body. An empty or non-JSON body raises JSONDecodeError (a
    # ValueError); answer 422 json_invalid as FastAPI Body() routes do, not 500.
    try:
        body = await request.json()
    except ValueError as e:
        raise RequestValidationError(
            [
                {
                    "type": "json_invalid",
                    "loc": ("body",),
                    "msg": "invalid JSON body",
                    "ctx": {"error": str(e)},
                }
            ]
        )

    # Validate before streaming. run_plane_stream builds RunAgentInput inside the
    # generator, after the 200 has been sent, so an invalid body (for example a
    # resume[] entry without `status`) would end the stream before RUN_STARTED with
    # no RUN_ERROR and no 4xx. Reject it here with FastAPI's standard 422 shape.
    from cli_agent_orchestrator.services.agui.run_plane import RunAgentInput

    try:
        RunAgentInput.model_validate(body)
    except ValidationError as e:
        raise RequestValidationError(
            [{**err, "loc": ("body", *err["loc"])} for err in e.errors(include_url=False)]
        )

    # Scope escalation: if resume[] is non-empty, require cao:write
    resume_entries = body.get("resume") or []
    if resume_entries:
        if not any(s in _scopes for s in (SCOPE_WRITE, SCOPE_ADMIN)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="cao:write required when resume[] is non-empty",
            )

    # Get approval construct from app state. Without a bridge nothing can process
    # resume[], so refuse it as the REST resume route does instead of reporting success.
    bridge = getattr(app.state, "approval_bridge", None)
    if resume_entries and bridge is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Approval bridge not initialized",
        )
    approval_construct = bridge.construct if bridge is not None else None

    # Build the snapshot function
    def _fleet_snapshot() -> Dict:
        return _agui_fleet_snapshot(list(_scopes), profiles=False)

    from fastapi.responses import StreamingResponse

    from cli_agent_orchestrator.services.agui.run_plane import (
        get_run_plane_content_type,
        run_plane_stream,
    )

    accept_header = request.headers.get("accept")
    content_type = get_run_plane_content_type(accept_header)

    # No bus: the fleet SseBus never ends, and a stock AG-UI client completes a
    # run only when the body ends. Live fleet activity is GET /agui/v1/stream.
    return StreamingResponse(
        run_plane_stream(
            input_data=body,
            approval_construct=approval_construct,
            snapshot_fn=_fleet_snapshot,
            accept=accept_header,
        ),
        media_type=content_type,
    )


# ---------------------------------------------------------------------------
# Run plane capabilities (AG-UI 1.0 AgentCapabilities, #1192)
# ---------------------------------------------------------------------------


@app.get("/agui/v1/capabilities")
async def agui_capabilities(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict[str, Any]:
    """Return the run plane's AG-UI 1.0 capabilities (GET /agui/v1/capabilities).

    The body is one ``AgentCapabilities`` object in the 1.0 schema shape. AG-UI
    leaves retrieval to the implementation, so CAO serves it beside
    ``POST /agui/v1/run``, at the same ``cao:read`` floor. The declaration is
    informative; the run's own events stay authoritative. It omits
    ``humanInTheLoop.approveWithEdits`` (each interrupt's ``responseSchema``
    says whether edit is accepted) and never declares ``transport.resumable``.

    Returns 404 when the AG-UI surface is disabled.
    """
    _require_agui_enabled()

    from cli_agent_orchestrator.services.agui.capabilities import build_capabilities

    return build_capabilities()


# Topology widget static bundle at /widgets/topology/ — the vanilla SSE-driven
# view consumed alongside the /events stream above. The mount is default-off
# (no-op unless CAO_MCP_APPS_ENABLED is set) and idempotent, so re-importing this
# module under dev/reload is safe.
mount_widget_static(app)


def _require_ephemeral_enabled(request: Request) -> Dict[str, Any]:
    """Gate the opt-in surface before reading an untrusted body."""
    from cli_agent_orchestrator.services import ephemeral_service

    try:
        settings = ephemeral_service.read_settings()
        ephemeral_service.require_enabled(settings)
        return settings
    except ephemeral_service.EphemeralPolicyError as exc:
        ephemeral_service.log_refusal(
            exc.rule, request.query_params.get("caller_id"), None, exc.detail
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.as_detail()) from None


@app.post(
    "/ephemeral-agents",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(_require_ephemeral_enabled)],
)
async def create_ephemeral_agent_endpoint(
    request: Request,
    caller_id: Optional[str] = None,
    settings: Dict[str, Any] = Depends(_require_ephemeral_enabled),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict[str, Any]:
    """Create an agent spec and files; raw input failures never echo submitted values."""
    from cli_agent_orchestrator.services import ephemeral_service

    try:
        try:
            raw = await request.json()
        except (ValueError, UnicodeError):
            error = ephemeral_service.EphemeralPolicyError(
                "invalid_spec", "body: json_invalid", 422
            )
            ephemeral_service.log_refusal(error.rule, caller_id, None, error.detail)
            raise HTTPException(status_code=422, detail=error.as_detail()) from None
        return await asyncio.to_thread(
            ephemeral_service.create_ephemeral_agent, raw, caller_id, settings
        )
    except ephemeral_service.EphemeralPolicyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.as_detail()) from None


@app.post("/ephemeral-agents/{name}/claim", dependencies=[Depends(_require_ephemeral_enabled)])
async def claim_ephemeral_agent_endpoint(
    name: str,
    request: Request,
    caller_id: Optional[str] = None,
    settings: Dict[str, Any] = Depends(_require_ephemeral_enabled),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict[str, Any]:
    """Claim with a single settings snapshot and redacted body validation."""
    from cli_agent_orchestrator.services import ephemeral_service

    try:
        try:
            raw = await request.json()
        except (ValueError, UnicodeError):
            error = ephemeral_service.EphemeralPolicyError(
                "invalid_request", "body: json_invalid", 422
            )
            ephemeral_service.log_refusal(error.rule, caller_id, None, error.detail)
            raise HTTPException(status_code=422, detail=error.as_detail()) from None
        return await asyncio.to_thread(
            ephemeral_service.claim_ephemeral_agent, name, raw, caller_id, settings
        )
    except ephemeral_service.EphemeralPolicyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.as_detail()) from None


@app.get("/agents/profiles")
async def list_agent_profiles_endpoint(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> List[Dict]:
    """List all available agent profiles from all configured directories."""
    try:
        from cli_agent_orchestrator.utils.agent_profiles import list_agent_profiles

        return list_agent_profiles()
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list agent profiles: {str(e)}",
        )


def _resolve_template_name(template: str) -> str:
    """Map a caller-supplied template id onto an enumerated template name.

    Returns the matching value from ``list_templates()`` (built from filesystem
    enumeration), never the caller's own string, so the identifier handed to the
    scaffold service — and thence to ``Path`` — is not derived from request
    data. This is the sanitizer that removes the taint CodeQL flags on the
    scaffold path expressions; the allowlist regex and ``_check_containment``
    remain as additional layers. Raises 404 for an unknown template.
    """
    from cli_agent_orchestrator.services.agent_scaffold import list_templates

    for known in list_templates():
        if known["name"] == template:
            return str(known["name"])
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Template not found: {template}",
    )


# The static sub-paths below (`/search`, `/templates`, and the template schema
# route) MUST stay declared ABOVE `/agents/profiles/{name}`. FastAPI resolves in
# declaration order, so moving them below would let the `{name}` route capture
# "search" and "templates" as profile names. test_api_profile_surface.py pins
# this ordering.
@app.get("/agents/profiles/search")
async def search_agent_profiles_endpoint(
    q: str = Query(description="Free-text capability keywords, e.g. 'monitor sqs'"),
    limit: int = Query(default=PROFILE_SEARCH_DEFAULT_LIMIT, ge=1, le=100),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> List[Dict]:
    """Rank installed agent profiles against ``q``.

    Delegates to ``services.profile_search.search_profiles`` so HTTP, the CLI
    (``cao profile find``) and the ``find_profiles`` MCP tool return identical
    ordering and scores — no ranking logic lives here. The service excludes
    profiles that ``load_agent_profile()`` would reject, and results are
    metadata-only: the profile prompt body is never returned.
    """
    from cli_agent_orchestrator.services.profile_search import search_profiles

    try:
        return search_profiles(q, limit=limit)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to search agent profiles: {str(e)}",
        )


@app.get("/agents/profiles/templates")
async def list_profile_templates_endpoint() -> List[TemplateSummary]:
    """List public scaffold-template metadata for profile creation."""
    from cli_agent_orchestrator.services.agent_scaffold import list_templates

    try:
        return [
            TemplateSummary(
                name=template["name"],
                description=template.get("description", ""),
            )
            for template in list_templates()
        ]
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list profile templates: {str(e)}",
        )


@app.get("/agents/profiles/templates/{category}/{name}/schema")
async def get_profile_template_schema_endpoint(category: str, name: str) -> Dict:
    """Return the JSON-Schema for one scaffold template.

    ``category`` and ``name`` are two path segments rather than one so the
    ``category/name`` template identifier survives routing without a
    percent-encoded slash. The pair is allowlist-validated here and the scaffold
    service re-checks containment independently.
    """
    from cli_agent_orchestrator.services.agent_scaffold import get_template_schema

    template = f"{category}/{name}"
    if not re.fullmatch(TEMPLATE_NAME_PATTERN, template):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid template name: {template}",
        )

    resolved = _resolve_template_name(template)
    try:
        schema = get_template_schema(resolved)
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    if schema is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No schema found for template '{template}'",
        )
    return schema


@app.post("/agents/profiles/templates/validate")
async def validate_profile_template_config_endpoint(
    request: TemplateConfigRequest,
) -> ValidateTemplateConfigResponse:
    """Validate a config against a template's JSON-Schema. Writes nothing.

    Deliberately NOT guarded by ``SCOPE_WRITE``. This is a POST only because the
    config travels in a JSON body rather than a query string; it mutates no
    state. The write-scope guard belongs on the create/edit routes that persist
    a profile, not on validation.
    """
    from cli_agent_orchestrator.services.agent_scaffold import validate_config

    resolved = _resolve_template_name(request.template)
    try:
        errors = validate_config(resolved, request.config)
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    return ValidateTemplateConfigResponse(valid=not errors, errors=errors)


@app.post("/agents/profiles/templates/preview")
async def preview_profile_template_endpoint(
    request: TemplateConfigRequest,
) -> PreviewTemplateResponse:
    """Render a template to markdown and return it. Writes nothing.

    Same non-mutating rationale as template validation: rendering is a pure function of
    the template and the supplied config. ``render_template`` validates the
    config first, so an invalid config returns 400 rather than partial output.
    """
    from cli_agent_orchestrator.services.agent_scaffold import render_template

    resolved = _resolve_template_name(request.template)
    try:
        content = render_template(resolved, request.config)
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    return PreviewTemplateResponse(template=request.template, content=content)


@app.post("/agents/profiles/validate")
async def validate_agent_profile_endpoint(
    request: ProfileValidationRequest,
) -> ProfileValidationResponse:
    """Validate a profile's frontmatter against the profile schema. Writes nothing.

    Distinct from ``/agents/profiles/templates/validate``, which checks a
    *template config* against that template's own schema. This checks a
    *finished profile* against ``agent_profile.schema.json`` plus CAO
    conventions, and is the HTTP equivalent of ``cao profile validate``.

    Deliberately NOT guarded by ``SCOPE_WRITE``, for the same reason as the
    template validate route: this is a POST only because the profile content
    travels in a JSON body rather than a query string, and it mutates no state.

    The response also carries the ``params`` block it read, so an editor can show
    the declarations without parsing YAML. The text is validated as submitted, with
    no ``${VAR}`` resolution, and each declaration is dumped the way the detail
    route dumps it.
    """
    from cli_agent_orchestrator.services.profile_validator import (
        validate_profile_text_with_params,
    )

    try:
        result = validate_profile_text_with_params(request.content)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    return ProfileValidationResponse(
        valid=not any(f.severity == "error" for f in result.findings),
        messages=[
            ProfileValidationMessage(severity=f.severity, message=f.message, path=f.path)
            for f in result.findings
        ],
        params=(
            None
            if result.params is None
            else {name: decl.model_dump(exclude_none=True) for name, decl in result.params.items()}
        ),
    )


@app.get("/agents/profiles/schema")
async def get_agent_profile_schema_endpoint() -> Dict:
    """Return the agent profile JSON-Schema.

    Lets a client render create and edit forms from the server's own schema
    definition instead of duplicating the field list. Declared above
    ``GET /agents/profiles/{name}`` because FastAPI matches in declaration
    order, and the path parameter would otherwise capture "schema" as a name.
    """
    from cli_agent_orchestrator.services.profile_validator import load_profile_schema

    return load_profile_schema()


def _profile_write_rejection(message: str, findings: Sequence[Any] = ()) -> HTTPException:
    """Build the one 400 a profile write route may return.

    Every 400 from the profile write and source routes carries this shape,
    ``{"message", "errors"}``, so a client parses one thing rather than switching
    on ``type(detail)``. ``errors`` is empty for a failure that is not
    attributable to a field, but the key is always present so a caller can
    iterate it unconditionally.

    Deliberately covers the service-raised ``InvalidProfileNameError`` paths too,
    not only schema findings. An unsafe name is a rejected input just like a
    schema violation, and returning a bare string for one and a dict for the
    other reintroduces exactly the type-switching this removes. The 404 and 409
    mappings keep FastAPI's conventional bare-string ``detail``: the status code
    already tells a client what happened and there are no findings to attach.
    """
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "message": message,
            "errors": [
                {"severity": f.severity, "message": f.message, "path": f.path} for f in findings
            ],
        },
    )


def _validate_profile_for_write(name: str, content: str) -> List[ProfileValidationMessage]:
    """Validate a submitted profile document and enforce name identity.

    Shared by ``POST /agents/profiles`` and ``PUT /agents/profiles/{name}`` so the
    two cannot drift apart on either rule.

    Runs the same validator the CLI and ``POST /agents/profiles/validate`` use, on
    the exact document being persisted rather than on a client-side approximation
    of it. Error-severity findings reject the write; warnings are returned so a
    client can surface them after a successful save.

    A profile has two identities: the storage key (its filename stem) and the
    frontmatter ``name``. ``parse_agent_profile_text`` treats the stem only as a
    fallback when frontmatter omits ``name``, so the two can diverge and nothing
    reconciles them: ``name: foo`` in ``bar.md`` loads as ``foo`` while being
    addressed as ``bar``. Requiring them to agree closes that without introducing
    a rename operation, which has its own failure semantics.

    Args:
        name: The storage name, authoritative.
        content: The full profile document.

    Returns:
        The warning-severity findings, if any.

    Raises:
        HTTPException: 400 if the document is unparseable, carries an
            error-severity finding, or declares a conflicting ``name``. See
            :func:`_profile_write_rejection` for the shared ``detail`` shape.
    """
    import frontmatter

    from cli_agent_orchestrator.services.profile_validator import validate_frontmatter

    def _reject(message: str, findings: Sequence[Any] = ()) -> None:
        raise _profile_write_rejection(message, findings)

    from cli_agent_orchestrator.utils import agent_profiles

    if agent_profiles.routes_to_ephemeral_store(name):
        _reject(f"Reserved ephemeral profile name: {name}")

    # Parsed once here, then handed to validate_frontmatter as metadata.
    # validate_profile_text would parse it again: its docstring exists precisely
    # to keep callers from duplicating the parse, and this function needs the
    # metadata anyway for the name check below.
    try:
        parsed = frontmatter.loads(content)
    except Exception as exc:
        _reject(f"Profile could not be parsed and was not written: {exc}")

    findings = validate_frontmatter(parsed.metadata)

    errors = [f for f in findings if f.severity == "error"]
    if errors:
        _reject("Profile failed validation and was not written.", errors)

    declared = parsed.metadata.get("name")
    if isinstance(declared, str) and declared != name:
        _reject(
            f"Frontmatter name '{declared}' does not match the profile name "
            f"'{name}'. They must agree; renaming a profile is not supported "
            f"through this endpoint."
        )

    return [
        ProfileValidationMessage(severity=f.severity, message=f.message, path=f.path)
        for f in findings
        if f.severity == "warning"
    ]


@app.get("/agents/profiles/{name}")
async def get_agent_profile_endpoint(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Return the full parsed content of a named agent profile.

    Note this response is *resolved*: ``load_agent_profile`` applies
    ``resolve_env_vars`` before parsing. Use ``GET /agents/profiles/{name}/source``
    when the document is going to be edited and written back.
    """
    try:
        profile = load_agent_profile(name)
        return profile.model_dump(exclude_none=True)
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


# Serializes the installs of install_agent_profile_endpoint only. Plugin installs and
# removals also reach install_agent(), when they refresh agents, and do not take it.
_profile_install_lock = asyncio.Lock()


@app.post("/agents/profiles/install")
async def install_agent_profile_endpoint(
    request: InstallAgentProfileRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> InstallResult:
    """Install an agent profile for a target provider.

    HTTP (and transitively ``cao-ops-mcp``, which calls this endpoint) is an
    untrusted surface. ``install_agent()`` only accepts bare profile names or
    https:// URLs; local filesystem paths are handled by the CLI entry point
    alone. A remote caller therefore cannot coerce the server into reading
    arbitrary ``.md`` files from disk.

    A client that has the file itself sends its text as ``content`` with the
    stem as ``source``. ``install_agent`` then takes its name branch, so a
    URL or path-shaped ``source`` is refused by the same name validator.
    """
    # install_agent() downloads URL sources and writes files, so it runs in a
    # thread: a slow profile host must not stall every other request. The lock
    # keeps this endpoint's installs one at a time, as they were on the event
    # loop, because the opencode.json and .env updates are unlocked
    # read-modify-write.
    async with _profile_install_lock:
        if request.content is not None:
            result = await asyncio.to_thread(
                install_agent,
                source=request.source,
                provider=request.provider,
                env_vars=request.env_vars,
                profile_content=request.content,
            )
        else:
            result = await asyncio.to_thread(
                install_agent,
                source=request.source,
                provider=request.provider,
                env_vars=request.env_vars,
            )
    if not result.success:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result.message)

    return result


@app.post("/agents/profiles", status_code=status.HTTP_201_CREATED)
async def create_agent_profile_endpoint(
    request: ProfileCreateRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> ProfileWriteResponse:
    """Create a profile in the local store from a supplied document.

    Named distinctly from ``POST /agents/profiles/install``, which installs from a
    bare name or an https:// URL. This one takes the document itself in the body.

    Validation runs on the exact submitted content before anything is persisted,
    so an invalid profile never reaches disk. Conflict detection is delegated to
    ``write_profile(overwrite=False)``, which checks for an existing file inside
    the write lock; a pre-check here would sit outside that critical section and
    let two concurrent creators both succeed.
    """
    from cli_agent_orchestrator.services.profile_store import (
        InvalidProfileNameError,
        ProfileExistsError,
        write_profile,
    )

    warnings = _validate_profile_for_write(request.name, request.content)

    try:
        write_profile(request.name, request.content, overwrite=False)
    except InvalidProfileNameError as exc:
        raise _profile_write_rejection(str(exc))
    except ProfileExistsError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    return ProfileWriteResponse(name=request.name, warnings=warnings)


@app.put("/agents/profiles/{name}")
async def replace_agent_profile_endpoint(
    name: str,
    request: ProfileReplaceRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> ProfileWriteResponse:
    """Replace an existing local-store profile. Never creates one.

    Backed by ``replace_profile``, which requires the target to exist *inside* the
    write lock. That is what makes a PUT naming a built-in or provider-managed
    profile a 404 rather than a silent create: the local store is the only place
    this resolves, so a built-in's name is simply not there. An upsert would
    instead write a local file that shadows the built-in on load, manufacturing
    exactly the condition ``duplicated_in`` exists to report.
    """
    from cli_agent_orchestrator.services.profile_store import (
        InvalidProfileNameError,
        ProfileNotFoundError,
        replace_profile,
    )

    warnings = _validate_profile_for_write(name, request.content)

    try:
        replace_profile(name, request.content)
    except InvalidProfileNameError as exc:
        raise _profile_write_rejection(str(exc))
    except ProfileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))

    return ProfileWriteResponse(name=name, warnings=warnings)


@app.delete("/agents/profiles/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_agent_profile_endpoint(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> None:
    """Delete a profile from the local store.

    Write-or-admin, the same guard as POST and PUT, so one credential completes
    the whole create/edit/delete cycle that issue #510 specifies. Scopes are a
    flat set here, not a hierarchy: ``require_any_scope`` tests membership, so
    admin-only would 403 a caller holding exactly ``cao:write`` and leave a
    client that can create and edit a profile unable to remove it.

    Most other ``DELETE`` routes on this service do require admin alone, but they
    remove *running or generated* state: sessions, terminals, workflows, flows,
    and bulk memory. A profile is an authored document, closer to
    ``DELETE /memory/relationships/{id}``, which is also write-or-admin. Removing
    one stops no in-flight work and destroys nothing that cannot be re-authored,
    and the deletion is already gated behind a confirmation in the UI.

    Built-in and provider-managed profiles are not deletable for the same reason
    they are not replaceable: ``delete_profile`` resolves only inside the local
    store, so their names raise ``ProfileNotFoundError``.
    """
    from cli_agent_orchestrator.services.profile_store import (
        InvalidProfileNameError,
        ProfileNotFoundError,
        delete_profile,
    )

    try:
        delete_profile(name)
    except InvalidProfileNameError as exc:
        raise _profile_write_rejection(str(exc))
    except ProfileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@app.get("/agents/profiles/{name}/source")
async def get_agent_profile_source_endpoint(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> ProfileSourceResponse:
    """Return a profile's document exactly as stored, unresolved.

    The authoring counterpart to ``GET /agents/profiles/{name}``. That route calls
    ``load_agent_profile``, which applies ``resolve_env_vars`` to the raw text
    *before* parsing, so substitution reaches the Markdown body as well as the
    frontmatter, and the substitution source is the managed CAO ``.env`` file.
    Using that response to pre-fill an editor and then PUT it back would persist
    resolved secret values into a plaintext profile. Unset variables stay
    intact, which would make the damage selective and silent.

    Reads across all configured stores, not only the local one, so a built-in can
    be fetched as the starting point for a clone. Writing it back still requires
    the local store, which is enforced by the write routes.

    Scope-gated like the profile reads beside it. This route was gated on its own
    when it was added here, on the #505 precedent that a *new* read route carries
    the gate while already-shipped ungated siblings are left alone; #606 has since
    gated those siblings too, so the asymmetry that reasoning managed no longer
    exists. Gating matters at least as much here as on the parsed route because
    this one returns the stored bytes verbatim from the local, provider, extra and
    built-in stores, including documents that fail to parse, whereas the parsed
    route can only return what the model accepts. Registered alongside them in
    ``test/api/test_auth_read_gating.py::_GATED_ROUTES``.
    """
    from cli_agent_orchestrator.utils.agent_profiles import _read_agent_profile_source

    try:
        return ProfileSourceResponse(name=name, content=_read_agent_profile_source(name))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise _profile_write_rejection(str(exc))


@app.get("/agents/providers")
async def list_providers_endpoint(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> List[Dict]:
    """List available providers with installation status."""
    import shutil

    provider_binaries = {
        "kiro_cli": "kiro-cli",
        "claude_code": "claude",
        "codex": "codex",
        "hermes": "hermes",
        "kimi_cli": "kimi",
        "qwen_cli": "qwen",
        "copilot_cli": "copilot",
        "opencode_cli": "opencode",
        "cursor_cli": "agent",
        "antigravity_cli": "agy",
        "omp": "omp",
        "grok_cli": "grok",
        "mcode": "mcode",
        "vibe": "vibe",
    }
    result = []
    for provider, binary in provider_binaries.items():
        installed = shutil.which(binary) is not None
        result.append({"name": provider, "binary": binary, "installed": installed})
    return result


@app.get("/settings/agent-dirs")
async def get_agent_dirs_endpoint(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Get configured agent directories per provider.

    Read-scope gated when auth is enabled: the response discloses local
    filesystem layout (home paths), so it gets the same floor as other reads.
    """
    from cli_agent_orchestrator.services.settings_service import (
        get_agent_dirs,
        get_disabled_agent_dirs,
        get_extra_agent_dirs,
    )

    return {
        "agent_dirs": get_agent_dirs(),
        "extra_dirs": get_extra_agent_dirs(),
        "disabled_dirs": get_disabled_agent_dirs(),
    }


@app.get("/fs/dirs")
async def list_directories(
    path: Optional[str] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """List the subdirectories of one server-side folder, for a folder picker.

    Directory names only: never file names, sizes, or contents. Accepts the
    same operator-typed spellings ``POST /sessions`` accepts for
    ``working_directory`` (``~``, quoted, Windows drive paths translated to the
    WSL mount) but never creates anything. Defaults to the server user's home.
    Hidden folders are listed after the visible ones rather than dropped,
    because provider homes (``~/.kiro``, ``~/.aws``) are exactly what an
    operator browsing for a profile directory is after.

    Read-scope gated when auth is enabled, like ``GET /settings/agent-dirs``.
    Be clear about what that gate protects: this endpoint ENUMERATES child
    directory names for any path the server user can read, which is a
    materially stronger disclosure than the existence-and-creatability oracle
    a caller already has through ``working_directory``. The one confinement
    is the path policy's blocked SUBTREES (``/etc``, ``/proc``, ``/sys``,
    ``/dev``, ``/root``, the system binary and library trees): nothing there
    can ever be a working directory, so nothing there is listed, at any depth.
    ``/`` and ``/tmp`` themselves stay listable so a picker can descend
    through them. Under the default localhost-only posture the rest is the
    operator reading their own filesystem; once auth is enabled it means a
    read-scope token can walk the allowed tree. Confining it to a configurable
    root is the obvious further hardening if that ever becomes the deployment
    shape.

    Off the event loop (haofeif, PR #1036 review, P2-1; +1 plauzy): every
    filesystem call this endpoint makes -- the ``realpath`` inside
    ``resolve_listable_path``, ``exists()``, ``is_dir()``, ``iterdir()`` and
    one stat per entry -- used to run inline on this ``async def``. A large
    directory on a slow mount then froze every other request for the whole
    listing (measured by the reviewer on a WSL host: 7.6 s for
    ``/mnt/c/Windows/System32``, with a concurrent ``/health`` waiting 7.3 s;
    42 s for ``WinSxS``). This PR translates ``C:\\...`` spellings for WSL
    operators, so a slow mount is an expected input, not a corner case.
    ``asyncio.to_thread``, exactly as ``POST /sessions/{name}/label`` and the
    ``/settings/*`` writers below already do for the same hazard (#382). The
    helper raises the same exceptions it always did, so the ``except`` arms
    are unchanged.
    """
    try:
        return await asyncio.to_thread(_list_directories_blocking, path)
    except PermissionError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No permission to read that folder",
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except OSError as e:
        # ENOTDIR, EIO, a stale network mount: the per-entry loop already
        # tolerates these, so the directory-level read should not 500 either.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not read that folder: {e}",
        )


def _list_directories_blocking(path: Optional[str]) -> Dict[str, Any]:
    """Worker-thread half of ``GET /fs/dirs``: resolve the folder and read its child names.

    Raises what the endpoint's ``except`` arms already handle -- ``ValueError``
    from the path policy and from the two probes, ``PermissionError`` and
    ``OSError`` from the reads -- so moving this body off the event loop did
    not change a single response.
    """
    # ``normalize_working_directory`` returns None for a blank or
    # quotes-only value, which must fall back to the documented home
    # default -- ``Path("")`` would silently resolve to the server's CWD.
    # Only the policy helper's canonical output reaches a filesystem call
    # below (realpath + containment + blocked-subtree check; CodeQL
    # py/path-injection): the normalized request string never does.
    normalized = normalize_working_directory(path) if path else None
    if normalized is None:
        resolved = Path.home().resolve()
    else:
        resolved = Path(resolve_listable_path(normalized, description="Folder"))
    # Both probes raise for the caller's try: a component over NAME_MAX makes
    # exists()/is_dir() raise OSError, which the endpoint turns into a 400.
    if not resolved.exists():
        raise ValueError(f"Folder does not exist: {resolved}")
    if not resolved.is_dir():
        raise ValueError(f"{str(resolved)!r} is not a folder")
    visible: List[str] = []
    hidden: List[str] = []
    for entry in sorted(resolved.iterdir(), key=lambda e: e.name.lower()):
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue  # unreadable entry (dangling symlink, EACCES): skip, not fail
        (hidden if entry.name.startswith(".") else visible).append(entry.name)
    parent = str(resolved.parent) if resolved.parent != resolved else None
    return {"path": str(resolved), "parent": parent, "dirs": visible + hidden}


class AgentDirsUpdate(BaseModel):
    agent_dirs: Optional[Dict[str, str]] = None
    extra_dirs: Optional[List[str]] = None
    disabled_dirs: Optional[List[str]] = None


@app.get("/settings/memory")
async def get_memory_settings_endpoint(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Return whether the memory subsystem is enabled (for UI feature discovery).

    ``settings_readable`` is additive: False means the two flags above are
    defaults resolved WITHOUT settings.json, not a deliberate configuration.
    """
    from cli_agent_orchestrator.services.settings_service import (
        is_learning_enabled,
        is_memory_enabled,
        settings_readable,
    )

    return {
        "enabled": is_memory_enabled(),
        "learning_enabled": is_learning_enabled(),
        "settings_readable": settings_readable(),
    }


@app.post("/settings/agent-dirs")
async def set_agent_dirs_endpoint(
    body: AgentDirsUpdate,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Update agent directories per provider (paths, extras, and disabled set)."""
    from cli_agent_orchestrator.services.settings_service import (
        get_agent_dirs,
        get_disabled_agent_dirs,
        get_extra_agent_dirs,
        set_agent_dirs,
        set_disabled_agent_dirs,
        set_extra_agent_dirs,
    )

    # Each writer is a locked read-modify-write of settings.json that polls
    # the file lock for up to 10 s when another writer holds it; inline on the
    # event loop that wait froze every other request (plauzy, #724 review).
    if body.agent_dirs:
        await asyncio.to_thread(set_agent_dirs, body.agent_dirs)
    if body.extra_dirs is not None:
        await asyncio.to_thread(set_extra_agent_dirs, body.extra_dirs)
    # After extras are persisted, so a just-added extra can be disabled in the
    # same request; set_disabled validates against the current known dirs.
    if body.disabled_dirs is not None:
        await asyncio.to_thread(set_disabled_agent_dirs, body.disabled_dirs)
    return {
        "agent_dirs": get_agent_dirs(),
        "extra_dirs": get_extra_agent_dirs(),
        "disabled_dirs": get_disabled_agent_dirs(),
    }


@app.get("/settings/skill-dirs")
async def get_skill_dirs_endpoint(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Get the global skill store path and user-added extra skill directories."""
    from cli_agent_orchestrator.constants import SKILLS_DIR
    from cli_agent_orchestrator.services.settings_service import get_extra_skill_dirs

    return {"skills_dir": str(SKILLS_DIR), "extra_dirs": get_extra_skill_dirs()}


class SkillDirsUpdate(BaseModel):
    extra_dirs: Optional[List[str]] = None


@app.post("/settings/skill-dirs")
async def set_skill_dirs_endpoint(
    body: SkillDirsUpdate,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Update user-added extra skill directories."""
    from cli_agent_orchestrator.constants import SKILLS_DIR
    from cli_agent_orchestrator.services.settings_service import (
        get_extra_skill_dirs,
        set_extra_skill_dirs,
    )

    result_extra: List[str] = []
    if body.extra_dirs is not None:
        # Off the loop for the same reason as POST /settings/agent-dirs.
        result_extra = await asyncio.to_thread(set_extra_skill_dirs, body.extra_dirs)
    return {
        "skills_dir": str(SKILLS_DIR),
        "extra_dirs": result_extra or get_extra_skill_dirs(),
    }


@app.get("/skills/{name}", response_model=SkillContentResponse)
async def get_skill_content(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> SkillContentResponse:
    """Return the full Markdown body for an installed skill."""
    try:
        skill_name = validate_skill_name(name)
        content = load_skill_content(skill_name)
        return SkillContentResponse(name=name, content=content)
    except SkillNameError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid skill name: {name}",
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to load skill: {str(e)}",
        )
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Skill not found: {name}",
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to load skill: {str(e)}",
        )


# =============================================================================
# Agent Plugins (Agent Plugins 1.0.0 and 1.1.0) — NOT the event-plugin system
# =============================================================================
# Added inline next to the /skills and /settings/skill-dirs handlers because
# api/main.py is flat (no routers package). The naming is decision M1, recorded
# by the issue author in #573; the surface does not ship to end users until it
# graduates (#1393), so every route below is gated on
# CAO_AGENT_PLUGINS_ENABLED (default off) and 404s without it — the routes are
# constructed but not executable, mirroring the AG-UI gate above. The scope
# dependencies are authorization, not the gate: they are a no-op when auth is
# disabled.


def _require_plugins_enabled() -> None:
    """Raise 404 when the agent-plugin surface is disabled (default-off).

    Requirement 16.5's ship-gate. Shares one predicate with the CLI group so the
    two surfaces cannot disagree about whether the surface is live.

    Applied as a **route dependency**, not as the handler's first statement, and
    that distinction is the gate: FastAPI validates the request body and solves
    the scope dependency *before* the handler body runs, so an in-body check still
    answered a malformed payload with 422 and an unauthorized caller with 401/403 —
    both of which disclose that the gated route exists. A route-level dependency is
    solved first, so every request to a disabled surface gets the same 404 an
    unregistered path would (verified for a malformed body and for a failing auth
    dependency). "First in the handler" is not "first in the request".
    """

    from cli_agent_orchestrator.agent_plugins.gate import agent_plugins_surface_enabled

    if not agent_plugins_surface_enabled():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="agent plugin surface disabled",
        )


class PluginInstallRequest(BaseModel):
    """Body for ``POST /plugins`` and ``POST /plugins/validate``."""

    source: str
    kind: Optional[str] = None
    """``"path"`` or ``"git"``. Inferred from the source string when omitted."""

    ref: Optional[str] = None
    subdir: Optional[str] = None
    force: bool = False


def _plugin_source(body: "PluginInstallRequest"):
    """Build a PluginSource, reusing the CLI's source-kind detection.

    Shared rather than reimplemented so a source string that installs from the
    CLI installs identically from the panel.
    """
    from cli_agent_orchestrator.agent_plugins.models import PluginSource
    from cli_agent_orchestrator.cli.commands.agent_plugin import _looks_like_git

    if body.kind == "git" or (body.kind != "path" and _looks_like_git(body.source)):
        kind: Literal["path", "git"] = "git"
    else:
        kind = "path"
    return PluginSource(kind=kind, location=body.source, ref=body.ref, subdir=body.subdir)


def _with_untrusted_warning(payload: Dict) -> Dict:
    """Attach the untrusted-content warning to an agent-plugin response.

    Every response describing a plugin carries it — list, install, validate, and
    the 422 body for an unloadable install — so a client cannot render an install
    affordance without having been handed the text to show beside it. Requirement
    22.1 puts the obligation on CAO, and a warning present only on the *list*
    response is satisfiable by a client that never calls list.

    That the unloadable-install 422 carries it too is the case worth stating:
    "this plugin is not loadable" is exactly the moment a user is deciding whether
    to try a different source, which is a decision about trust.
    """
    return {**payload, "untrusted_content_warning": UNTRUSTED_CONTENT_WARNING}


@app.get("/plugins", dependencies=[Depends(_require_plugins_enabled)])
async def list_agent_plugins(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """List installed agent plugins with findings and projected skill names.

    Also reports, per plugin, which live sessions reference a skill it provides,
    so a client can render the removal warning *before* the operator commits to
    a DELETE.

    Read-scope gated when auth is enabled, following ``GET /settings/agent-dirs``
    and for a strictly larger version of its reason. That route is gated because it
    discloses local filesystem layout; this one discloses that **plus** live
    operational state: every plugin's original source path or repository URL, and
    per plugin the terminal IDs, session names, profile names, and skill names of
    running work. The read floor rather than write/admin, because read-only
    callers — the web panel, a status script — are exactly who this is for.
    """
    from cli_agent_orchestrator.agent_plugins.installer import affected_sessions_by_plugin
    from cli_agent_orchestrator.agent_plugins.store import InstalledPluginStore

    store = InstalledPluginStore()
    # Deliberately does NOT sweep dangling projections. This is a GET a panel
    # polls, and `sweep_dangling_projections` mutates the filesystem — a read
    # route that deletes things is both surprising and, on the event loop, a
    # per-poll directory walk. The sweep still runs where it belongs: on every
    # projection rebuild, i.e. install and removal. Read paths already tolerate a
    # dangling link on their own (`list_skills()` gates on `is_dir()` and
    # `SKILL.md is_file()`, both False rather than raising for a broken link), so
    # nothing here depends on having swept first.
    # One live-state walk for the whole response. Calling `affected_sessions`
    # per record re-enumerated sessions, terminals and profiles for every plugin —
    # identical work each time, on a route a panel polls.
    affected_by_plugin = affected_sessions_by_plugin(store=store)

    plugins = []
    for record in store.list_installed():
        entry = record.to_dict()
        entry["affected_sessions"] = [
            session.to_dict() for session in affected_by_plugin.get(record.name, [])
        ]
        plugins.append(entry)

    return _with_untrusted_warning({"plugins": plugins})


@app.post(
    "/plugins",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(_require_plugins_enabled)],
)
async def install_agent_plugin(
    body: PluginInstallRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Install an agent plugin from a local path or a git URL."""
    from cli_agent_orchestrator.agent_plugins.installer import (
        PluginBusyError,
        PluginInstallError,
        install,
    )

    try:
        # Offloaded: a git source can block in `subprocess.run` for up to 300s and a
        # large local source blocks in `copytree`. Run on the event loop, that window
        # is one where the server serves no health/session request and runs no status
        # or inbox task. `asyncio.to_thread` is the convention already used throughout
        # this module.
        outcome = await asyncio.to_thread(install, _plugin_source(body), force=body.force)
    except PluginBusyError as exc:
        # 409, not 400: nothing is wrong with the request -- it collided with
        # another lifecycle operation and is safe to retry verbatim. Placed BEFORE
        # the PluginInstallError branch because it subclasses it; the wider handler
        # would otherwise answer 400 and tell the operator to change their request.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PluginInstallError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to install agent plugin: {exc}",
        )

    if not outcome.installed:
        # A plugin that is not loadable is the caller's input being wrong, not a
        # server fault: return the full report so the panel can render every
        # finding rather than a bare error string.
        raise HTTPException(
            status_code=422,
            detail=_with_untrusted_warning(outcome.to_dict()),
        )
    return _with_untrusted_warning(outcome.to_dict())


@app.post("/plugins/validate", dependencies=[Depends(_require_plugins_enabled)])
async def validate_agent_plugin(
    body: PluginInstallRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Validate a plugin source without installing it.

    Scope-gated despite installing nothing, unlike the other ``/validate``
    endpoints, which are pure computation over a document the caller already
    supplied. This one **resolves the source first**: a git source is cloned and
    a path source is copied into staging. That is real outbound network and disk
    work performed on the caller's behalf, so exempting it on the strength of the
    shared ``/validate`` suffix would be reading the name rather than the
    behaviour.
    """
    from cli_agent_orchestrator.agent_plugins.installer import PluginInstallError, validate_source

    try:
        # Offloaded for the same reason as the install path: validating a source
        # resolves it first, which clones or copies before any parsing happens.
        report = await asyncio.to_thread(validate_source, _plugin_source(body))
    except PluginInstallError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to validate agent plugin: {exc}",
        )
    return _with_untrusted_warning(report.to_dict())


@app.delete("/plugins/{name}", dependencies=[Depends(_require_plugins_enabled)])
async def uninstall_agent_plugin(
    name: str,
    purge_data: bool = False,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Uninstall an agent plugin.

    The response reports which live sessions referenced a skill this plugin
    provided. Note that reporting is all this endpoint can do — the
    warn-and-confirm gate itself belongs to the client, which must render that
    information and wait for the operator *before* issuing the DELETE.
    """
    from cli_agent_orchestrator.agent_plugins.installer import (
        PluginBusyError,
        PluginInstallError,
        uninstall,
    )

    try:
        # Offloaded: removal walks the store and rebuilds the skill projection,
        # both synchronous filesystem work.
        outcome = await asyncio.to_thread(uninstall, name, purge_data=purge_data)
    except PluginBusyError as exc:
        # 409, not 400: nothing is wrong with the request -- it collided with
        # another lifecycle operation and is safe to retry verbatim. Placed BEFORE
        # the PluginInstallError branch because it subclasses it; the wider handler
        # would otherwise answer 400 and tell the operator to change their request.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PluginInstallError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to uninstall agent plugin: {exc}",
        )
    # Deliberately NOT warned: removal is the safe direction, and a warning about
    # installing untrusted content beside a successful uninstall is noise that
    # trains operators to ignore the text where it matters.
    return outcome.to_dict()


def _launch_options(plan: LaunchPlan | None) -> dict[str, Any]:
    return {"launch_plan": plan} if plan is not None else {}


def _claimed_ephemeral(agent_profile: str | None, claim_id: str | None) -> bool:
    # A claimed ephemeral launch is asked only when its stored spec declared auto (#1068).
    # A claim on an installed profile claims nothing, so that launch is routed as usual.
    return claim_id is not None and profile_source(agent_profile) is TargetKind.EPHEMERAL


async def _prepare_delegation(
    req: DelegationRequest, claim_id: str | None, caller_id: str | None
) -> LaunchPlan | None:
    """#1068 D2 (provisional M7): decide after the claim and before the bind."""
    if not _claimed_ephemeral(req.agent_profile, claim_id):
        return await prepare_launch(req)
    from cli_agent_orchestrator.services import ephemeral_service

    assert req.agent_profile is not None and claim_id is not None
    if req.model is not None:
        return None  # The launch refuses a per-call model and ends the claim; nothing is asked.
    name = req.agent_profile
    try:
        inputs = ephemeral_service.decision_inputs(name, claim_id, caller_id, req.provider)
        if inputs is None:
            return None
        # Q2 (provisional): the decided model applies only through this launch plan.
        plan = await prepare_launch(
            replace(
                req,
                target_kind=TargetKind.EPHEMERAL,
                field_states=inputs.field_states,
                policy=inputs.policy,
                purpose=inputs.purpose,
                description=inputs.description,
                provider_options=inputs.provider_options,
                launch_tier=inputs.launch_tier,
                network_granted=inputs.network_granted,
            )
        )
        # The operator may have changed the policy while the decider ran: recheck the
        # launched values before the bind, whatever the outcome, and even when the engine
        # returned no plan, as an effort-only launch can (#1083).
        try:
            decided = ephemeral_service.recheck_decided(
                name,
                claim_id,
                caller_id,
                _recorded_tier(plan) if plan is not None else None,
                plan.effort if plan is not None else None,
                plan.model if plan is not None else None,
                # #1099: only the engine sets the provider; the recheck can only refuse it.
                provider=plan.provider if plan is not None else None,
            )
        except BaseException:
            _bind_unlaunched(plan)
            raise
        if decided is not None:
            # #1083 Q1 (provisional): a decided effort applies to this launch only, through
            # the launch plan, like the decided model (#1068 Q2). The live profile keeps the
            # stored effort, so a launch that fails before the bind leaves nothing behind.
            if decided.model is not None:
                if plan is None:
                    plan = LaunchPlan(model=decided.model)
                elif decided.model != plan.model:
                    plan = replace(plan, model=decided.model)
            if decided.effort is not None:
                if plan is None:
                    plan = LaunchPlan(effort=decided.effort)
                elif decided.effort != plan.effort:
                    plan = replace(plan, effort=decided.effort)
    except DecisionInputError as error:
        raise ephemeral_service.decision_refusal(name, claim_id, caller_id, error) from None
    except BaseException:
        ephemeral_service.end_claim(name, claim_id)
        raise
    if plan is not None:
        ephemeral_service.record_decided(name, claim_id, plan.record_ids)
    return plan


def _recorded_tier(plan: LaunchPlan) -> str | None:
    """The tier an on-mode answer's record says it applied to this plan, if there is one."""
    for record_id in plan.record_ids:
        try:
            row = app.state.decision_engine.store.get(record_id)
        except Exception:
            # No record content and no traceback: the error can carry the row's values.
            logger.warning("Decision record read failed")
            return None
        if row and row["point"] == "model.route" and row["outcome"] in ("applied", "capped"):
            value = row["applied_value"]
            return value if isinstance(value, str) else None
    # No applied/capped record: either nothing was applied, or the store couldn't write or
    # read one (its warning is the signal). Either way, recheck_decided reverse-maps the
    # plan's own model through the settings snapshot it validates: an installed target
    # already applies this way regardless of the record.
    return None


def _bind_unlaunched(plan: LaunchPlan | None) -> None:
    if plan is not None:
        try:
            bind_launch(plan, launch_status="not_launched")
        except Exception:
            logger.warning("Decision launch cleanup bind failed", exc_info=True)


def _idempotent_create_failed_response(exc: IdempotentCreateFailed) -> JSONResponse:
    """The 424 for a keyed replay of a failed original create (review on PR #773).

    ``detail`` stays the cause string. ``terminal_id`` names the failed
    terminal's row when its rollback retained it for a deferred provider
    cleanup, so the caller has a handle to delete it, and is null otherwise
    (issue #943).

    Both come from the exception's declared caller-facing fields, never from
    ``str(exc)`` (CodeQL py/stack-trace-exposure): a subclass or a future
    ``__str__`` cannot then widen what this response discloses.
    """
    return JSONResponse(
        status_code=status.HTTP_424_FAILED_DEPENDENCY,
        content={"detail": exc.detail, "terminal_id": exc.terminal_id},
    )


def _set_launch_note(response: Response, plan: LaunchPlan | None) -> None:
    if plan is not None:
        try:
            note = launch_note(plan)
            if note:
                response.headers[DECISION_RESPONSE_HEADER] = note
        except Exception:
            logger.warning("Decision response header could not be built", exc_info=True)


@app.post("/sessions", response_model=Terminal, status_code=status.HTTP_201_CREATED)
async def create_session(
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    agent_profile: str,
    provider: Optional[str] = None,
    session_name: Optional[str] = None,
    working_directory: Optional[str] = None,
    allowed_tools: Optional[str] = None,
    memory_manager: Optional[str] = None,
    engine: Optional[KiroEngine] = None,
    model: Optional[str] = None,
    use_worktree: bool = False,
    idempotency_key: Optional[str] = None,
    lookup_only: bool = False,
    resume_session_id: Optional[str] = None,
    create_working_directory: bool = False,
    caller_id: Optional[TerminalId] = None,
    body: Optional[CreateSessionBody] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Terminal | JSONResponse:
    """Create a new session with exactly one terminal.

    ``caller_id`` (optional): the terminal that ran ``cao launch``. It is
    recorded as the new terminal's creator and the caller's recorded delegation
    ceiling bounds the new terminal, as on ``POST /sessions/{name}/terminals``
    (403 when the requested tools exceed it, or when the caller has no row on
    this node). Omitted: an operator launch, unchanged. Rejected (400) together
    with a body ``caller_ceiling``. It is a client assertion under the shared
    bearer.

    When ``memory_manager`` is truthy, a sidecar ``memory_manager`` terminal is
    spawned asynchronously in the same tmux session — provider initialization
    can take 15-30s and would otherwise block the HTTP response past the
    client's request timeout. The worker's first message may arrive before
    the curator reaches IDLE; ``get_curated_memory_context`` falls back to
    Phase 1 in that window.

    ``body.env_vars`` is the optional operator-forwarded env map
    from ``cao launch --env``. It travels in the JSON body — not the query
    string — so values potentially containing secrets do not land in
    cao-server's HTTP access log. See issue #248.

    When ``body.initial_message`` is present, session creation reuses the
    existing deferred terminal-initialization path: the response is returned
    after the session and terminal record are created, then provider
    initialization and message delivery continue in the background. This
    narrows the create-then-send window but is not a transactional operation;
    deferred failures follow terminal_service's existing logging and best-
    effort cleanup behavior.

    ``model`` is an optional per-launch override. It uses the same validation
    and provider handoff as the existing terminal-creation endpoint.

    ``body.group``/``body.metadata`` are the #432 discovery fields, set on
    the initial terminal at creation time (``group`` is also updatable later
    via ``PATCH /terminals/{id}/group``, ``metadata`` via the
    ``update_metadata`` MCP tool).

    ``body.inject_memory_at_start`` asks prompt-capable providers to receive
    memory through their launch prompt when no initial message is supplied.
    It defaults to false so orchestration, workflow, handoff, and direct HTTP
    callers retain task-aware first-message delivery. ``cao launch`` sets it
    only when that command will not deliver a first message.

    ``use_worktree`` (issue #100 Phase 1; review on PR #634): provision an
    isolated git worktree for this terminal instead of sharing
    ``working_directory`` as given, mirroring ``POST
    /sessions/{name}/terminals``'s parameter of the same name. Previously only
    that sibling endpoint threaded it through to
    ``terminal_service.create_terminal`` -- a fresh (no existing session)
    caller requesting a worktree had it silently dropped.

    ``idempotency_key`` (review on PR #634, issue #616): a caller-supplied
    token making a retry of this exact request safe. Supply the SAME key on
    a retry (e.g. after the original response was lost) and this endpoint
    returns the terminal the first, already-committed attempt created,
    instead of creating a second one -- see
    ``terminal_service.create_terminal``'s docstring for the mechanics.
    Omitted (default): today's behavior, no retry protection.

    The key is scoped by a fingerprint of the request, not matched on its own
    (issue #944), so presenting a key that a DIFFERENT request already claimed
    creates a fresh terminal for this request (idempotent for its own retries)
    rather than returning that other request's terminal. It is not refused:
    answering differently for a key in use than for an unused one would tell
    the caller whether someone else holds the key. With ``lookup_only`` both
    cases answer **404**. A key whose terminal has since been torn down is
    stale and simply creates fresh.

    ``create_working_directory`` (#724; contract ruled on PR #1036, comment
    6392043764): opt in to CREATING ``working_directory`` when it
    does not exist yet. Default false, which is the must-exist behavior every
    caller has always had, so the fail-fast contract the MCP ``handoff`` and
    ``assign`` tools document ("must exist and be accessible") stays true for
    them: they send nothing and a typo'd path is still a correctable error
    rather than an empty tree the worker silently starts in. The Web UI sends
    true, because an operator typing a path into a folder field is asking for
    it. Creation is not a bypass of the path policy: a missing target is still
    judged under #345 D5 by its nearest existing ancestor, and the ``mkdir``
    happens at the point of use inside ``create_terminal``'s locked section,
    after every check that can refuse the request, so a refused create leaves
    nothing on disk.
    """
    initial_message = body.initial_message if body else None
    initial_message_orchestration_type = None
    if body and body.memory_pack is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="memory_pack is only supported on local assign and handoff",
        )
    # Structural caps on group/metadata (call-me-ram, PR #433 review) are
    # enforced by CreateSessionBody's own field_validators above — invalid
    # values fail Pydantic body parsing and FastAPI returns 422 automatically,
    # before this function body ever runs.
    launch_plan: LaunchPlan | None = None
    try:
        if session_name is not None:
            # terminal_service.create_terminal prepends SESSION_PREFIX
            # ("cao-") if missing, so an API caller's 64-char valid name
            # would become 68 chars and fail downstream validation. Check
            # the *effective* prefixed value here so the rejection happens
            # at the boundary with a clear message.
            validate_tmux_name(ensure_session_prefix(session_name), "session_name")
        if model is not None:
            _validate_model_id(model)
        if resume_session_id is not None:
            _validate_resume_session_id(resume_session_id)
        if initial_message == "":
            raise ValueError("initial_message must not be empty")
        if body and body.initial_message_orchestration_type:
            if initial_message is None:
                raise ValueError("initial_message_orchestration_type requires initial_message")
            try:
                initial_message_orchestration_type = OrchestrationType(
                    body.initial_message_orchestration_type
                )
            except ValueError:
                raise ValueError(
                    "invalid initial_message_orchestration_type: "
                    f"{body.initial_message_orchestration_type!r}"
                )
        # Accept the spellings an operator actually types into a browser field
        # (``~``, Explorer-quoted, Windows drive paths on WSL) and reject an
        # unusable one as a clear 400 here, instead of a 500 deep in tmux. The
        # normalization is purely lexical: whether the directory is ALLOWED
        # (blocked system directories, judged on the nearest existing ancestor
        # for a missing target -- #345 D5) and whether it EXISTS are decided by
        # terminal_service at the point of use, after the duplicate-session and
        # terminal-cap checks, where the directory is also created, so a request
        # rejected anywhere along the way leaves nothing behind (plauzy, #724).
        # No policy call here: callers that mock the service (the MCP handler
        # tests pass a fictional /workspace) must see the service's answer.
        working_directory = normalize_working_directory(working_directory)

        # Parse comma-separated allowed_tools string into list
        allowed_tools_list = allowed_tools.split(",") if allowed_tools else None

        if lookup_only and not idempotency_key:
            raise ValueError("lookup_only requires an idempotency_key")
        # Passed only when set, so the ordinary create call stays
        # byte-identical for every existing caller (review on PR #773).
        optional_kwargs: Dict[str, Any] = {"lookup_only": True} if lookup_only else {}
        if caller_id is not None:
            optional_kwargs["caller_id"] = caller_id
        if body and body.stop_hook_workplace is not None:
            _check_stop_hook(body, provider, agent_profile, caller_id)
            optional_kwargs["stop_hook_workplace"] = body.stop_hook_workplace
        launch_provider = provider
        if body and body.delegation_message is not None and not lookup_only:
            decision_provider = provider
            if decision_provider is None:
                decision_provider = resolve_provider(agent_profile, fallback_provider="kiro_cli")
            launch_provider = decision_provider
            launch_plan = await prepare_launch(
                DelegationRequest(
                    kind="handoff" if body.delegation_kind else "assign",
                    provider=decision_provider,
                    agent_profile=agent_profile,
                    model=model,
                    message=body.delegation_message,
                    use_worktree=use_worktree,
                    owner=launch_owner("create_session", body),
                    target_kind=profile_source(agent_profile),
                )
            )
        description_options: Dict[str, Any] = (
            {"description": body.description}
            if body and "description" in body.model_fields_set
            else {}
        )
        result = await session_service.create_session(
            provider=launch_provider,
            agent_profile=agent_profile,
            session_name=session_name,
            working_directory=working_directory,
            allowed_tools=allowed_tools_list,
            registry=get_plugin_registry(request),
            env_vars=body.env_vars if body else None,
            engine=engine,
            initial_message=initial_message,
            initial_message_orchestration_type=initial_message_orchestration_type,
            inject_memory_at_start=body.inject_memory_at_start if body else False,
            model=model,
            use_worktree=use_worktree,
            idempotency_key=idempotency_key,
            resume_session_id=resume_session_id,
            group=body.group if body else None,
            metadata=body.metadata if body else None,
            create_working_directory=create_working_directory,
            **description_options,
            **_launch_options(launch_plan),
            caller_ceiling=body.caller_ceiling if body else None,
            spawn_primitive=_spawn_primitive_for_create(body, "operator_launch"),
            launched_from_terminal_id=body.launched_from_terminal_id if body else None,
            **optional_kwargs,
        )

        if (
            not lookup_only
            and memory_manager
            and str(memory_manager).lower() in ("true", "1", "yes")
        ):
            registry = get_plugin_registry(request)
            sidecar_provider = provider or DEFAULT_PROVIDER
            sidecar_session = result.session_name
            # The sidecar gets its OWN key, DERIVED from the caller's (review on
            # PR #634, issue #616). This spawn is unconditional -- it runs after
            # create_session whether the primary was created or resolved from an
            # existing key -- and the returned Terminal cannot say which, so two
            # identical keyed requests used to spawn two memory_manager workers
            # for one primary: the exact no-duplicate-workers criterion the key
            # exists to hold.
            #
            # Deriving a key rather than plumbing a created-vs-reused flag out
            # through both create endpoints is the smaller correct fix, and it is
            # strictly stronger: the sidecar create becomes idempotent in its own
            # right, so the second request reuses the FIRST sidecar even in the
            # races a boolean would miss (both requests seeing "created", or the
            # first response being lost before the flag is read). The suffix
            # keeps it out of the primary's namespace so it can never collide
            # with the caller's own key.
            #
            # Sidecar args are all derived from the primary request or its
            # result, so a genuine retry fingerprints identically and hits;
            # anything else gets its own fingerprint-scoped slot (issue #944).
            sidecar_idempotency_key = (
                f"{idempotency_key}:memory-manager-sidecar" if idempotency_key else None
            )

            # The sidecar is bounded by the primary's recorded ceiling (below), so
            # under a narrow primary (one that lacks fs_list or @cao-mcp-server)
            # the background create is refused. A refusal that only reaches
            # logger.warning in a background task leaves the operator with a
            # launch that reported success and no sidecar, so the bound is
            # checked HERE, with the same comparator, and the outcome rides on
            # the response as ``memory_manager`` for `cao launch` to print.
            # On kiro_cli this also asks the create's agent check (#1074), so a
            # memory_manager not installed for Kiro reads `refused` here rather
            # than `scheduled` and a log line. Off the loop: it reads agent files.
            refusal = await asyncio.to_thread(
                terminal_service.memory_sidecar_refusal,
                result,
                provider=sidecar_provider,
                working_directory=working_directory,
            )
            if refusal is not None:
                logger.warning(f"memory_manager sidecar not launched: {refusal}")
                result.memory_manager = {"state": "refused", "detail": refusal}
                return result
            result.memory_manager = {"state": "scheduled", "detail": None}

            async def _spawn_sidecar() -> None:
                try:
                    from cli_agent_orchestrator.services import terminal_service

                    await terminal_service.create_terminal(
                        provider=sidecar_provider,
                        agent_profile="memory_manager",
                        session_name=sidecar_session,
                        working_directory=working_directory,
                        registry=registry,
                        idempotency_key=sidecar_idempotency_key,
                        # The sidecar is a helper of the primary, not a new
                        # authority: it is bounded by the PRIMARY's recorded
                        # delegation ceiling (read from its row), so a restricted
                        # primary cannot gain an unbounded supervisor-role sidecar
                        # that launches what the primary may not.
                        delegating_terminal_id=result.id,
                        spawn_primitive="sidecar",
                    )
                except Exception as e:
                    logger.warning(f"Failed to spawn memory_manager sidecar: {e}")

            background_tasks.add_task(_spawn_sidecar)

        _set_launch_note(response, launch_plan)
        return result

    except IdempotencyKeyNotFound as e:
        # lookup_only found nothing committed for this key (review on PR #773).
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except IdempotentCreateFailed as e:
        # A replay of a create whose initialization failed (review on PR #773).
        # A distinct status, so the caller reports that cause and does not
        # mistake it for a retryable server error.
        return _idempotent_create_failed_response(e)
    except TerminalLimitError as e:
        # Node is at its tracked-terminal cap (CAO_MAX_TERMINALS) — a capacity
        # rejection, not a bad request: the caller should retry on another node.
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(e))
    except EphemeralPolicyError as e:
        raise HTTPException(status_code=e.status_code, detail=e.as_detail()) from None
    except DecisionInputError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except DelegationCeilingError as e:
        # The created terminal would hold tools its caller may not delegate; an
        # authorization refusal, not a bad request or a missing resource.
        raise HTTPException(status_code=e.status_code, detail=str(e)) from None
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except WorktreeError as e:
        # use_worktree=true against a working_directory that isn't a git
        # repo, or the 'git worktree add' itself failed -- a client-input
        # problem, not a server crash. Mirrors POST /sessions/{name}/terminals.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create session: {str(e)}",
        )

    finally:
        _bind_unlaunched(launch_plan)


@app.get("/sessions")
async def list_sessions(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> List[Dict]:
    try:
        return session_service.list_sessions()
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list sessions: {str(e)}",
        )


class SessionLabelUpdate(BaseModel):
    # Strip BEFORE the cap is applied (haofeif, PR #1036 review, label-length
    # note): pydantic's str core schema strips first and length-checks the
    # stripped value, so a 58-character label pasted with a trailing newline's
    # worth of spaces is accepted and stored, instead of a 422 for a value that
    # fits. ``set_session_label`` strips too -- it is the guard for non-HTTP
    # callers -- and the two now agree on what counts as 60 characters.
    model_config = ConfigDict(str_strip_whitespace=True)

    # One cap, shared with the service: a longer label is a 422 here rather
    # than a silent truncation to 60 on the way to disk (#724 review, twice).
    label: str = Field(..., max_length=SESSION_LABEL_MAX_LENGTH)


@app.post("/sessions/{session_name}/label")
async def set_session_label_endpoint(
    session_name: str,
    body: SessionLabelUpdate,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Set, or clear with an empty string, a friendly display name for a session.

    Stored separately from the tmux session name so nothing that references
    the real name (terminals, DB rows, the backend) is disturbed: a pure
    display alias, surfaced as ``label`` on ``GET /sessions`` and
    ``GET /sessions/{name}``. Trimmed and capped server-side; the response
    carries the label as stored (``None`` once cleared).

    The name is prefix-normalized exactly as ``POST /sessions`` normalizes it
    at creation (``demo`` -> ``cao-demo``), so an operator who labels using
    the name they created with reaches the same session the listing and the
    teardown key off. Without that, the write would succeed and store an entry
    that never surfaces and is never cleared (gutosantos82, #724 review).

    Setting a label requires the session to exist (404 otherwise), so
    settings.json never accumulates entries nothing will ever read or clear.
    Clearing is allowed regardless: a session killed outside ``delete_session``
    leaves its label behind, and this is the only way to remove it.

    A settings.json that exists but cannot be read makes the set a 500 with
    the file untouched, rather than the label-only file it used to become.

    Off the event loop (plauzy, #724 review, blocking item 2): the existence
    probe is a tmux subprocess and the write polls the settings file lock for
    up to ``DEFAULT_LOCK_TIMEOUT_SECONDS`` (10 s). Run inline on this
    ``async def`` they froze every other request -- ``/health``, every SSE
    stream -- for as long as another writer held the lock (reproduced: one
    heartbeat tick in 1.8 s). ``asyncio.to_thread``, as ``GET`` and ``DELETE
    /sessions/{name}`` already do for the identical hazard (#382). Both steps
    also run under the session's lifecycle lock (haofeif, #724 review, P3):
    a teardown that completes between an unlocked existence check and the
    write would otherwise clear the label and then watch this request persist
    an orphan one, inherited by the next same-name session.
    """
    effective = ensure_session_prefix(session_name)
    try:
        validate_tmux_name(effective, "session_name")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    try:
        labels = await asyncio.to_thread(_set_session_label_locked, effective, body.label)
    except ValueError as e:
        # The service refuses a label with control characters (ANSI escapes,
        # line breaks): stored verbatim it would be echoed into every listing.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return {"session_name": effective, "label": labels.get(effective)}


def _set_session_label_locked(session_name: str, label: str) -> Dict[str, str]:
    """Worker-thread half of ``POST /sessions/{name}/label``: probe and write under the lifecycle lock."""
    from cli_agent_orchestrator.services.session_lock import session_lifecycle_lock
    from cli_agent_orchestrator.services.settings_service import set_session_label

    with session_lifecycle_lock(session_name):
        if label.strip() and not get_backend().session_exists(session_name):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Session '{session_name}' not found",
            )
        return set_session_label(session_name, label)


@app.get("/sessions/{session_name}")
async def get_session(
    session_name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    # Same naming contract as POST /sessions and DELETE: a bare name is the
    # caller's alias for the prefixed CAO session, so GET /sessions/demo reads
    # cao-demo instead of 404ing right after POST /sessions/demo/label
    # succeeded (plauzy, #724 review). Validate the EFFECTIVE name, before the
    # try block, so a malformed name surfaces as 400 instead of being mapped
    # to 404 by the not-found handler below.
    session_name = ensure_session_prefix(session_name)
    try:
        validate_tmux_name(session_name, "session_name")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    try:
        # session_service.get_session() calls status_monitor.get_status() once per
        # terminal in the session, which for a PROCESSING terminal can shell out to a
        # real tmux capture-pane subprocess (the stale-PROCESSING fallback). A session
        # with N processing terminals would otherwise fork N times inline on the event
        # loop per request — and the web UI polls this endpoint. Run it off the loop,
        # matching GET /terminals/{id}'s established pattern for the identical hazard.
        return await asyncio.to_thread(session_service.get_session, session_name)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get session: {str(e)}",
        )


@app.delete("/sessions/{session_name}")
async def delete_session(
    request: Request,
    session_name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_ADMIN)),
) -> Dict:
    # Same naming contract as POST /sessions: a bare name is the caller's alias
    # for the prefixed CAO session, never a reference to a personal tmux session
    # of that name. Canonicalise here so DELETE /sessions/dev tears down
    # cao-dev and can never reach an operator's own "dev".
    session_name = ensure_session_prefix(session_name)
    try:
        validate_tmux_name(session_name, "session_name")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    try:
        # Off the event loop: teardown is fully synchronous (tmux kills, FIFO
        # cleanup, DB writes) and has wedged the whole server — /health
        # included — when a FIFO operation stalled in the kernel (issue #382).
        # A worker thread bounds the blast radius of any future stall to this
        # one request.
        result = await asyncio.to_thread(
            session_service.delete_session, session_name, registry=get_plugin_registry(request)
        )
        deleted = result.get("deleted") or []
        errors = result.get("errors") or []
        deferred = (isinstance(errors, list) and bool(errors)) or (
            isinstance(deleted, (list, tuple)) and session_name not in deleted
        )
        if deferred:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"cleanup deferred for session '{session_name}'; "
                    "retry delete after residual Grok processes exit"
                ),
            )
        return {"success": True, **result}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete session: {str(e)}",
        )


@app.post(
    "/sessions/{session_name}/terminals",
    response_model=Terminal,
    status_code=status.HTTP_201_CREATED,
)
async def create_terminal_in_session(
    request: Request,
    response: Response,
    session_name: str,
    agent_profile: str,
    provider: Optional[str] = None,
    working_directory: Optional[str] = None,
    allowed_tools: Optional[str] = None,
    engine: Optional[KiroEngine] = None,
    caller_id: Optional[TerminalId] = None,
    defer_init: bool = False,
    model: Optional[str] = None,
    use_worktree: bool = False,
    idempotency_key: Optional[str] = None,
    lookup_only: bool = False,
    expect_callback: bool = False,
    claim_id: Optional[str] = Query(default=None, pattern=r"^[0-9a-f]{32}$"),
    create_working_directory: bool = False,
    body: Optional[CreateTerminalBody] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Terminal | JSONResponse:
    """Create additional terminal in existing session.

    ``defer_init=true``: return as soon as the tmux window is created and the
    terminal is registered in the DB, without waiting for the CLI provider to
    reach IDLE. Provider initialization runs as a background task; when
    ``body.initial_message`` is also provided it is sent to the terminal via
    the same task once init completes. Used by the MCP `assign` tool to keep
    tool-call latency well under kiro-cli 2.11's ~60s per-tool client
    timeout, and to allow multiple concurrent assigns to run their init
    phases in parallel.

    The message payload lives in the JSON body (``initial_message``,
    ``initial_message_orchestration_type``) rather than query params so prompt
    content isn't exposed in HTTP access logs and isn't subject to URL-length
    limits.

    ``model``: optional explicit override, applied ahead of the agent
    profile's own static ``model`` field (where the resolved provider
    supports it -- see ``terminal_service.create_terminal``'s own docstring).
    Lets a caller pin a specific model for one worker without needing a
    dedicated agent profile.

    ``use_worktree`` (issue #100 Phase 1): provision an isolated git worktree
    for this terminal instead of sharing ``working_directory`` as given. A
    plain boolean routing flag, so it stays a query param alongside
    ``defer_init`` rather than moving into the JSON body. Runs synchronously
    before the deferred-init background task (if any) is scheduled, so it
    applies the same way regardless of ``defer_init``.

    ``idempotency_key`` (review on PR #634, issue #616): a caller-supplied
    token making a retry of this exact request safe. Supply the SAME key on
    a retry (e.g. after the original response was lost) and this endpoint
    returns the terminal the first, already-committed attempt created,
    instead of creating a second one -- see
    ``terminal_service.create_terminal``'s docstring for the mechanics.
    Omitted (default): today's behavior, no retry protection.

    The key is scoped by a fingerprint of the request, not matched on its own
    (issue #944), so presenting a key that a DIFFERENT request already claimed
    creates a fresh terminal for this request (idempotent for its own retries)
    rather than returning that other request's terminal. It is not refused:
    answering differently for a key in use than for an unused one would tell
    the caller whether someone else holds the key. With ``lookup_only`` both
    cases answer **404**. A key whose terminal has since been torn down is
    stale and simply creates fresh.

    ``create_working_directory`` (#724; contract ruled on PR #1036, comment
    6392043764): opt in to CREATING ``working_directory`` when it
    does not exist yet. Default false, so the fail-fast contract the MCP
    ``handoff`` and ``assign`` tools document ("must exist and be accessible")
    stays true -- they reach this route and send nothing, and a typo'd path
    remains a correctable error instead of an empty tree the worker silently
    starts in. See ``POST /sessions`` for the policy and point-of-use details.
    """
    launch_plan: LaunchPlan | None = None
    try:
        validate_tmux_name(session_name, "session_name")
        if model is not None:
            _validate_model_id(model)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if caller_id is None:
        # An in-session create is how a running terminal adds a worker beside
        # itself (assign/handoff name their caller). Without caller_id the
        # server has nothing to bound the new terminal by and would launch it
        # unbounded; an operator creates a session with POST /sessions instead.
        # caller_id remains a client assertion under the shared bearer (see
        # docs/api.md); requiring it closes the omission, not the substitution.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "caller_id is required: an in-session terminal is created on behalf of "
                "the terminal that delegates to it and is bounded by that terminal's "
                "recorded delegation ceiling. Operator launches use POST /sessions."
            ),
        )
    try:
        if provider is None:
            resolved_provider = resolve_provider(agent_profile, fallback_provider="kiro_cli")
        else:
            resolved_provider = provider

        # Parse comma-separated allowed_tools string into list
        allowed_tools_list = allowed_tools.split(",") if allowed_tools else None

        initial_message = body.initial_message if body else None
        if body and body.memory_pack is not None:
            from cli_agent_orchestrator.services.memory_briefing import check_memory_pack

            try:
                check_memory_pack(body.memory_pack)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None

        # The initial-message payload is only delivered on the deferred-init
        # path; create_terminal() ignores it otherwise. Reject it explicitly
        # when defer_init is false rather than silently dropping it, which would
        # surface later as a "worker never received task" mystery.
        if (
            not defer_init
            and body
            and (
                body.initial_message is not None
                or body.initial_message_orchestration_type is not None
            )
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "initial_message / initial_message_orchestration_type require "
                    "defer_init=true; they are not delivered on the synchronous path"
                ),
            )

        # Deferred init only makes sense when a message will follow — we
        # still accept the flag alone (no message) for future non-assign uses.
        orch_type = None
        if body and body.initial_message_orchestration_type:
            try:
                orch_type = OrchestrationType(body.initial_message_orchestration_type)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"invalid initial_message_orchestration_type: "
                        f"{body.initial_message_orchestration_type!r}"
                    ),
                )

        if lookup_only and not idempotency_key:
            # A malformed request, not a missing resource: this endpoint maps
            # ValueError to 404, so reject it here as a 400.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="lookup_only requires an idempotency_key",
            )
        # Same operator-typed spellings POST /sessions accepts (see there);
        # lexical only. The path policy and the creation both happen inside
        # terminal_service once the session-not-found and terminal-cap checks
        # have passed, so a rejected request never leaves a tree behind.
        # Runs BEFORE the decision call below so a malformed path is a cheap
        # 400 rather than a wasted route decision.
        try:
            working_directory = normalize_working_directory(working_directory)
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

        # Passed only when set, so the ordinary create call stays
        # byte-identical for every existing caller (review on PR #773).
        lookup_kwargs: Dict[str, Any] = {"lookup_only": True} if lookup_only else {}
        if body and not lookup_only and body.delegation_message is not None:
            launch_plan = await _prepare_delegation(
                DelegationRequest(
                    kind="handoff" if body.delegation_kind else "assign",
                    provider=resolved_provider,
                    agent_profile=agent_profile,
                    model=model,
                    message=body.delegation_message,
                    use_worktree=use_worktree,
                    owner=launch_owner("create_terminal_in_session", body),
                    target_kind=profile_source(agent_profile),
                ),
                claim_id,
                caller_id,
            )
        spawn_primitive = _spawn_primitive_for_create(body, "unknown")
        create_kwargs = dict(
            provider=resolved_provider,
            agent_profile=agent_profile,
            session_name=session_name,
            new_session=False,
            working_directory=working_directory,
            allowed_tools=allowed_tools_list,
            registry=get_plugin_registry(request),
            defer_init=defer_init,
            initial_message=initial_message,
            initial_message_orchestration_type=orch_type,
            memory_pack=body.memory_pack if body else None,
            description=body.description if body else None,
            engine=engine,
            model=model,
            use_worktree=use_worktree,
            idempotency_key=idempotency_key,
            claim_id=claim_id,
            create_working_directory=create_working_directory,
            **_launch_options(launch_plan),
        )
        existing = None
        if body and body.task_id:
            from cli_agent_orchestrator.services import task_service
            from cli_agent_orchestrator.services.settings_service import is_tasks_enabled

            if not is_tasks_enabled():
                raise HTTPException(status_code=404, detail="tasks disabled")
            try:
                current_task = await asyncio.to_thread(task_service.get, body.task_id)
                if current_task["owner"] != str(caller_id):
                    raise PermissionError("only the task owner may assign a worker")
                if current_task["state"] != "ready" and not (
                    idempotency_key and current_task["state"] == "assigned"
                ):
                    raise ValueError("task must be ready and owned by caller")
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except (ValueError, KeyError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if idempotency_key:
                idempotency_key = f"{idempotency_key}:task:{body.task_id}"
                create_kwargs["idempotency_key"] = idempotency_key
                if current_task["state"] == "assigned":
                    try:
                        existing = await terminal_service.create_terminal(
                            caller_id=caller_id,
                            lookup_only=True,
                            spawn_primitive=spawn_primitive,
                            **create_kwargs,
                        )
                    except IdempotencyKeyNotFound as exc:
                        if lookup_only:
                            raise
                        raise HTTPException(
                            status_code=409, detail="task already assigned"
                        ) from exc
                    if str(existing.id) != current_task["assignee"]:
                        raise HTTPException(
                            status_code=409, detail="task assigned to another worker"
                        )
        if body and body.task_id and not is_tasks_enabled():
            raise HTTPException(status_code=404, detail="tasks disabled")
        result = existing or await terminal_service.create_terminal(
            caller_id=caller_id,
            spawn_primitive=spawn_primitive,
            **create_kwargs,
            **lookup_kwargs,
        )
        try:
            if body and body.task_id:
                try:
                    linked_task = await asyncio.to_thread(task_service.get, body.task_id)
                    if linked_task["state"] == "assigned" and linked_task["assignee"] == str(
                        result.id
                    ):
                        pass
                    elif current_task["state"] == "assigned":
                        raise ValueError("idempotency key does not match the assigned worker")
                    else:
                        try:
                            launch_record = await asyncio.to_thread(
                                get_launch_record, str(result.id)
                            )
                            worker_launch_id = (launch_record or {}).get("id")
                        except Exception:
                            worker_launch_id = None
                            logger.warning("Task assignment launch record read failed")
                        await asyncio.to_thread(
                            task_service.assign,
                            body.task_id,
                            actor=str(caller_id),
                            assignee=str(result.id),
                            worker_launch_id=worker_launch_id,
                        )
                        _backlog_hint()
                except (ValueError, KeyError, PermissionError) as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
            # Written before the response so the caller cannot go idle before the
            # server knows it is waiting on this worker. An idempotent replay returns
            # the worker the first attempt created, whose edge already exists. Any
            # edge counts, closed ones too: a replay after the first edge closed
            # would otherwise write an edge that is never armed (the first attempt
            # already delivered the task) and would stay OPEN for good.
            if expect_callback:
                existing_edge = await asyncio.to_thread(find_any_edge, caller_id, result.id)
                # The wait of a follow-up says nothing about the first task (#2015).
                if existing_edge is not None and await asyncio.to_thread(
                    delegation_callback_service.hides_a_cut_off_task, existing_edge
                ):
                    existing_edge = None
                if existing_edge is None:
                    # A repeat running at the same time may have opened it since the look
                    # above. Then this is that edge, and whoever closes it sends the notice.
                    edge = await asyncio.to_thread(
                        delegation_callback_service.try_twice,
                        lambda: create_delegation_edge(
                            caller_id, result.id, EdgeSource.ASSIGN, once=True
                        ),
                    )
                    settled = False
                    if terminal_service.last_create_was_replay():
                        delivery = result.initial_delivery
                        if delivery is None:
                            metadata = await asyncio.to_thread(get_terminal_metadata, result.id)
                            delivery = (metadata or {}).get("initial_delivery")
                        if (
                            isinstance(delivery, dict)
                            and delivery.get("state") == "failed"
                            and delivery.get("kind") == "interrupted"
                        ):
                            try:
                                await asyncio.to_thread(
                                    delegation_callback_service.try_twice,
                                    lambda: delegation_callback_service.handle_task_never_delivered(
                                        result.id, registry=get_plugin_registry(request)
                                    ),
                                )
                                settled = True
                            except Exception:
                                logger.warning(
                                    "Could not settle delegation edge after interrupted init for %s",
                                    result.id,
                                    exc_info=True,
                                )
                    if not settled:
                        await asyncio.to_thread(
                            delegation_callback_service.end_late_wait,
                            edge,
                            get_plugin_registry(request),
                        )
                        await asyncio.to_thread(
                            delegation_callback_service.refresh_waiting_labels, [caller_id]
                        )
            _set_launch_note(response, launch_plan)
            return result
        except Exception:
            if (
                body
                and body.task_id
                and existing is None
                and not lookup_only
                and not terminal_service.last_create_was_replay()
            ):
                try:
                    await asyncio.to_thread(
                        terminal_service.delete_terminal, result.id, end_reason="deleted"
                    )
                except Exception:
                    logger.warning("Could not delete terminal after launch failure")
            raise
    except HTTPException:
        # Deliberate 4xx (e.g. the initial_message/defer_init guard, invalid
        # orchestration_type) — propagate as-is instead of masking as a 500.
        raise
    except IdempotencyKeyNotFound as e:
        # lookup_only found nothing committed for this key (review on PR #773).
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except IdempotentCreateFailed as e:
        # A replay of a create whose initialization failed (review on PR #773).
        # A distinct status, so the caller reports that cause and does not
        # mistake it for a retryable server error.
        return _idempotent_create_failed_response(e)
    except (
        KiroV3Refusal,
        KiroCapabilityError,
        KiroAgentPathError,
        KiroAgentIdentityError,
    ) as e:
        # These subclass ValueError, so they must precede the generic arm below —
        # a rejected configuration is a bad request, not a missing resource. Matches
        # POST /sessions, which already returns 400 for the identical failure.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except WorkingDirectoryError as e:
        # Also a ValueError subclass, also ahead of the generic arm: a working
        # directory the policy refuses or the OS cannot create at the point of
        # use (#724) is a bad request, not a missing session.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except TerminalLimitError as e:
        # Node is at its tracked-terminal cap (CAO_MAX_TERMINALS) — a capacity
        # rejection, not a bad request or a missing session: the caller should
        # retry on another node.
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(e))
    except EphemeralPolicyError as e:
        raise HTTPException(status_code=e.status_code, detail=e.as_detail()) from None
    except DecisionInputError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except DelegationCeilingError as e:
        # The requested allowed_tools (client string or profile resolution)
        # exceed what the caller_id row may delegate: 403, before the generic
        # ValueError arm, and never masked as "session not found".
        raise HTTPException(status_code=e.status_code, detail=str(e)) from None
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except WorktreeError as e:
        # use_worktree=true against a working_directory that isn't a git repo,
        # or the 'git worktree add' itself failed -- a client-input problem,
        # not a server crash.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.exception("Unexpected error creating terminal in session")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create terminal: {str(e)}",
        )

    finally:
        _bind_unlaunched(launch_plan)


@app.post(
    "/sessions/{session_name}/terminals:operator",
    response_model=Terminal,
    status_code=status.HTTP_201_CREATED,
)
async def create_terminal_in_session_as_operator(
    request: Request,
    session_name: str,
    agent_profile: str,
    provider: Optional[str] = None,
    working_directory: Optional[str] = None,
    allowed_tools: Optional[str] = None,
    engine: Optional[KiroEngine] = None,
    model: Optional[str] = None,
    use_worktree: bool = False,
    idempotency_key: Optional[str] = None,
    create_working_directory: bool = False,
    body: Optional[OperatorTerminalBody] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Terminal | JSONResponse:
    """Add a terminal to an EXISTING session as the operator.

    The sibling ``POST /sessions/{name}/terminals`` is how a running terminal
    adds a worker beside itself and requires ``caller_id`` (403 without it);
    ``POST /sessions`` is the operator's launch but always starts a NEW
    session. This is the operator's form of the in-session create: no
    delegating terminal exists, so the new terminal records the profile's
    declared ceiling exactly as a ``POST /sessions`` launch does. The Web UI's
    "Add Agent" action uses it.

    It is a distinct sub-path rather than a flag on the sibling so that no
    request shape a client already sends can land here by accident: an older
    agent client that omits ``caller_id`` on the sibling still gets its 403,
    and nothing it sends is reinterpreted as an operator launch. A request
    that reaches this path AND names a caller (``caller_id``,
    ``caller_ceiling`` or ``delegating_terminal_id`` in the query or body, or
    a body ``env_vars`` carrying the remote-assign callback environment) is
    refused with 400: that is an agent asking to be recorded unbounded while
    still identifying itself, and the caller-identified create belongs on the
    sibling route where the ceiling applies.

    Residual, shared with ``POST /sessions``: under the shared bearer the
    server cannot tell an operator client from an agent's process that chooses
    to send no identity at all (docs/tool-restrictions.md, "What the server can
    and cannot know"); binding caller identity to an authenticated terminal is
    the tracked follow-up. Synchronous only: no ``defer_init``, no initial
    message; a message is sent to the created terminal afterwards.

    ``create_working_directory`` (#724; contract ruled on PR #1036, comment
    6392043764): as on ``POST /sessions``. The Web UI's "Add
    Agent" sends true; the default is the must-exist behavior.
    """
    try:
        validate_tmux_name(session_name, "session_name")
        if model is not None:
            _validate_model_id(model)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    identity = _caller_identity_in_operator_request(request, body)
    if identity:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "the operator form of the in-session create carries no caller identity, "
                f"but this request names one ({', '.join(identity)}). A terminal created "
                "on behalf of a delegating terminal uses POST /sessions/{name}/terminals "
                "with caller_id, where the caller's recorded delegation ceiling applies."
            ),
        )
    try:
        if provider is None:
            resolved_provider = resolve_provider(agent_profile, fallback_provider="kiro_cli")
        else:
            resolved_provider = provider
        allowed_tools_list = allowed_tools.split(",") if allowed_tools else None

        # Same operator-typed spellings the sibling route and POST /sessions
        # accept (see there); lexical only. This route IS the Web UI's "Add
        # Agent", so it is an operator-facing create and gets the operator path
        # handling: a typed ``~/src/app`` or ``"C:\\src\\app"`` would otherwise
        # reach the backend verbatim.
        try:
            working_directory = normalize_working_directory(working_directory)
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

        # No caller_id, delegating_terminal_id or caller_ceiling: the operator
        # branch of create_terminal, which records the profile's declared
        # ceiling (test_launch_path_invariant.py classifies this site).
        return await terminal_service.create_terminal(
            provider=resolved_provider,
            agent_profile=agent_profile,
            session_name=session_name,
            new_session=False,
            working_directory=working_directory,
            allowed_tools=allowed_tools_list,
            registry=get_plugin_registry(request),
            description=body.description if body else None,
            engine=engine,
            model=model,
            use_worktree=use_worktree,
            idempotency_key=idempotency_key,
            create_working_directory=create_working_directory,
            spawn_primitive="operator_add",
        )
    except HTTPException:
        raise
    except IdempotentCreateFailed as e:
        # A keyed replay of a failed original, as on the other create routes
        # (review on PR #773).
        return _idempotent_create_failed_response(e)
    except (
        KiroV3Refusal,
        KiroCapabilityError,
        KiroAgentPathError,
        KiroAgentIdentityError,
    ) as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except WorkingDirectoryError as e:
        # A ValueError subclass, so it must precede the generic arm below, whose
        # 404 means "session not found": a directory the policy refuses or the
        # OS cannot create at the point of use (#724) is a bad request. Same
        # ordering as the sibling route.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except TerminalLimitError as e:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(e))
    except EphemeralPolicyError as e:
        raise HTTPException(status_code=e.status_code, detail=e.as_detail()) from None
    except DelegationCeilingError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e)) from None
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except WorktreeError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.exception("Unexpected error creating operator terminal")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create terminal: {str(e)}",
        )


@app.get("/sessions/{session_name}/terminals")
async def list_terminals_in_session(
    session_name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> List[Dict]:
    """List a session's terminals, oldest first.

    The order is significant and part of this endpoint's contract: **index 0 is
    the session's oldest surviving terminal**, which is normally its conductor.
    `cao session status` and `cao session list` rely on it to label the
    Conductor, and they reach it through this endpoint rather than the database,
    so the guarantee has to be stated here too.

    "Normally" is deliberate: if the conductor's own terminal is deleted while
    the session lives on, index 0 becomes the oldest remaining worker. Treat it
    as best-effort rather than as an identity. Clients needing a different order
    (most-recently-active first, say) should sort client-side on `last_active`
    rather than assume this one will change.
    """
    try:
        validate_tmux_name(session_name, "session_name")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    try:
        from cli_agent_orchestrator.services.session_service import (
            list_current_session_terminals,
        )
        from cli_agent_orchestrator.services.terminal_service import with_live_status

        # Each row also carries the live ``status`` (an in-memory read), as the single
        # terminal route does, so a client need not fetch every terminal to show it.
        return with_live_status(list_current_session_terminals(session_name))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list terminals: {str(e)}",
        )


@app.get("/terminals/{terminal_id}", response_model=Terminal)
async def get_terminal(
    terminal_id: TerminalId,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Terminal:
    try:
        # get_terminal reads status_monitor.get_status(), which for a
        # PROCESSING terminal does a fresh detection that can shell out to
        # tmux (blocking subprocess). This endpoint is polled heavily by
        # wait_until_terminal_status, so run it off the loop to keep the
        # server responsive under concurrent orchestration.
        terminal = await asyncio.to_thread(terminal_service.get_terminal, terminal_id)
        try:
            return Terminal(**terminal)
        except ValidationError as e:
            # A ValueError too, but the row exists: a 404 here would report a live
            # worker as deleted, and ``cao launch`` stops polling on a 4xx.
            # Two fields are not named after their column; the detail names the column.
            columns = {"name": "tmux_window", "session_name": "tmux_session"}
            fields = "; ".join(
                f"{'.'.join(str(columns.get(str(part), part)) for part in error['loc'])}: "
                f"{error['msg']}"
                for error in e.errors()
            )
            raise unreadable_terminal_row(terminal_id, fields) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except TerminalNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get terminal: {str(e)}",
        )


@app.patch("/terminals/{terminal_id}/group", response_model=Terminal)
async def update_terminal_group_endpoint(
    terminal_id: TerminalId,
    body: UpdateGroupBody,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Terminal:
    """Replace a terminal's group array (#432).

    Lets a consumer whose own grouping can change after a terminal already
    exists (e.g. harness-control folder/project reassignment,
    harness-control#92) keep ``group`` from going stale. ``group`` is
    required in the request body: an explicit ``null`` or ``[]`` clears it
    (opting the terminal back out of discovery), while omitting the field
    entirely is rejected with 422 rather than silently clearing it.
    """
    try:
        updated = await asyncio.to_thread(terminal_service.update_group, terminal_id, body.group)
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Terminal '{terminal_id}' not found"
            )
        terminal = await asyncio.to_thread(terminal_service.get_terminal, terminal_id)
        return Terminal(**terminal)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update terminal group: {str(e)}",
        )


@app.patch("/terminals/{terminal_id}/description", response_model=Terminal)
async def update_terminal_description_endpoint(
    terminal_id: TerminalId,
    body: UpdateDescriptionBody,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Terminal:
    try:
        updated = await asyncio.to_thread(
            terminal_service.update_description, terminal_id, body.description
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail=f"Terminal '{terminal_id}' not found")
    return Terminal(**await asyncio.to_thread(terminal_service.get_terminal, terminal_id))


@app.patch("/terminals/{terminal_id}/metadata", response_model=Terminal)
async def update_terminal_metadata_endpoint(
    terminal_id: TerminalId,
    body: UpdateMetadataBody,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Terminal:
    """Replace a terminal's free-form metadata dict (#432).

    Called by the running agent itself via the ``update_metadata`` MCP tool
    (as well as by any other authorized API caller). Whole-dict replace, not
    a merge -- concurrent calls are last-write-wins (tedswinyar, PR #433
    review); an acceptable design for this field, but callers should re-send
    the full intended dict rather than assuming a partial update accumulates.
    """
    try:
        updated = await asyncio.to_thread(
            terminal_service.update_metadata, terminal_id, body.metadata
        )
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Terminal '{terminal_id}' not found"
            )
        terminal = await asyncio.to_thread(terminal_service.get_terminal, terminal_id)
        return Terminal(**terminal)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update terminal metadata: {str(e)}",
        )


@app.get("/terminals/{terminal_id}/siblings")
async def list_terminal_siblings(
    terminal_id: TerminalId,
    depth: Optional[int] = Query(
        default=None,
        ge=1,
        description=(
            "How many leading elements of this terminal's own group to match "
            "against. Omit for the widest scope this terminal is allowed to "
            "see (its full own group). Server clamps to at most len(own "
            "group) — can never exceed it. depth=0 is rejected (422) rather "
            "than silently reinterpreted as an unscoped, all-terminals query."
        ),
    ),
    cross_session: bool = Query(
        default=False,
        description=(
            "Sibling discovery is session-scoped by default (issue #432 "
            "design discussion, 2026-07-17/18): results are additionally "
            "filtered to this terminal's own tmux session unless this is "
            "explicitly set to true. Prevents two unrelated CAO sessions "
            "that happen to reuse the same group prefix from silently "
            "discovering each other."
        ),
    ),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> List[Dict]:
    """List sibling terminals sharing a leading prefix of this terminal's own group (#432).

    ``terminal_id`` in the URL IS the caller's resolved identity — the MCP
    ``list_siblings`` tool passes its own ``CAO_TERMINAL_ID`` here, never a
    client-supplied "who am I" claim (same mechanism ``send_message``/
    ``handoff`` already use). This endpoint only ever compares against THAT
    terminal's own persisted ``group``, so a caller can never request a scope
    wider than its own group no matter what ``depth`` is passed. A terminal
    with no ``group`` set finds no siblings — it participates in no
    discovery — rather than erroring or matching everything.

    Session-scoped by default: results are also filtered to this terminal's
    own ``tmux_session`` unless ``cross_session=true`` is explicitly passed
    (issue #432 design discussion). ``group`` is an organizational label,
    not a security boundary — on a default install with auth disabled, a
    worker already has local shell access, so nothing here provides tenant
    isolation even with session scoping applied; see docs/api.md.

    Each result includes a ``status`` (tedswinyar, PR #433 review): a live,
    point-in-time snapshot, not a guarantee. A handoff terminal can still
    complete and delete itself between this call returning and a caller's
    follow-up message to it, so callers should still expect sends to an
    apparently-live sibling to occasionally fail.
    """
    try:
        # 404 if the terminal itself doesn't exist, distinct from "exists but
        # has no group" (empty list result, not an error — #432).
        await asyncio.to_thread(terminal_service.get_terminal, terminal_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    try:
        return await asyncio.to_thread(
            terminal_service.list_siblings, terminal_id, depth=depth, cross_session=cross_session
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list siblings: {str(e)}",
        )


@app.get("/terminals/{terminal_id}/lineage")
async def get_terminal_lineage(
    terminal_id: TerminalId,
    up: bool = Query(
        default=True, description="Include the launch that started this one, its parent, and so on."
    ),
    down: bool = Query(
        default=True,
        description="Include the launches this one started, their children, and so on.",
    ),
    depth: int = Query(
        default=lineage_service.DEFAULT_DEPTH,
        ge=1,
        le=lineage_service.MAX_DEPTH,
        description="How many levels to walk in each direction.",
    ),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict[str, Any]:
    """Who started this agent, and whom it started (issue #1667, P0-1).

    Reads the ``spawn_edges`` lineage through ``lineage_service.walk_lineage``,
    which in-process callers use directly. Nodes are launches, keyed on the launch
    and never on the reusable terminal id, plus a ``run`` node for a workflow run
    that started a step and an ``unresolved`` node for a parent terminal that the
    child's edge names without a launch. ``truncated`` is true when ``depth`` or
    the node cap left a node out.

    The root is the terminal id's newest open launch, or its newest launch when
    none is open, so an agent that has ended still shows its team. 404 only when
    the terminal id has no launch record. Content-free: ids, labels and times. Read
    scope, like ``GET /journal``.
    """
    try:
        return await asyncio.to_thread(
            lineage_service.walk_lineage, terminal_id, up=up, down=down, depth=depth
        )
    except lineage_service.LineageNotFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No launch is recorded for terminal {terminal_id}",
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to read lineage: {str(e)}",
        )


@app.get("/terminals/{terminal_id}/memory-context")
async def get_terminal_memory_context(
    terminal_id: TerminalId,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
):
    """Return the CAO memory context block for a terminal as plain text.

    Used by the Kiro AgentSpawn hook to inject memory into agent context.
    Returns empty 200 if no memories exist for this terminal.
    """
    from fastapi.responses import PlainTextResponse

    try:
        from cli_agent_orchestrator.services.memory_service import MemoryService

        svc = MemoryService()
        context = svc.get_memory_context_for_terminal(terminal_id)
        return PlainTextResponse(content=context)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get memory context: {str(e)}",
        )


@app.get("/terminals/{terminal_id}/working-directory", response_model=WorkingDirectoryResponse)
async def get_terminal_working_directory(
    terminal_id: TerminalId,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> WorkingDirectoryResponse:
    """Get the current working directory of a terminal's pane."""
    try:
        working_directory = terminal_service.get_working_directory(terminal_id)
        return WorkingDirectoryResponse(working_directory=working_directory)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get working directory: {str(e)}",
        )


_HISTORY_REFUSAL = f"{HISTORY_UNAVAILABLE}. Nothing was typed: try again in a few minutes."
_ANSWER_UNREAD = f"{HISTORY_UNAVAILABLE}. Try again in a few minutes."
# How long ``mode=last`` and the quick replies wait for their turn, as they did when all reads
# shared a connection. In this time another history read ends or is marked as a hang.
_TURN_WAIT_S = 10.0


class PromptAnswerRequest(BaseModel):
    answer: Optional[str] = None
    key: Optional[str] = None
    status_generation: int
    prompt_digest: Optional[str] = None
    server_run_id: Optional[str] = None


_prompt_answer_locks_guard = threading.Lock()
_prompt_answer_locks: Dict[str, Tuple[threading.Lock, int]] = {}
_answered_generations: Dict[str, int] = {}
_prompt_answer_server_run_id = uuid.uuid4().hex


def _prompt_digest(terminal: Dict, output: str) -> str:
    from cli_agent_orchestrator.utils.text import strip_terminal_escapes

    window = [line for line in strip_terminal_escapes(output).splitlines()[-30:] if line.strip()][
        -8:
    ]
    snapshot = json.dumps(
        [terminal.get("provider"), terminal.get("output_generation"), window],
        ensure_ascii=False,
    )
    return hashlib.sha256(snapshot.encode("utf-8")).hexdigest()


@contextmanager
def _hold_prompt_answer_lock(terminal_id: str):
    with _prompt_answer_locks_guard:
        lock, refs = _prompt_answer_locks.get(terminal_id, (threading.Lock(), 0))
        _prompt_answer_locks[terminal_id] = (lock, refs + 1)
    try:
        with lock:
            yield
    finally:
        with _prompt_answer_locks_guard:
            _, refs = _prompt_answer_locks[terminal_id]
            if refs == 1:
                del _prompt_answer_locks[terminal_id]
            else:
                _prompt_answer_locks[terminal_id] = (lock, refs - 1)


@app.get("/terminals/{terminal_id}/answer-options")
async def terminal_answer_options(
    terminal_id: TerminalId,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    try:

        def read_options() -> Dict:
            with _hold_prompt_answer_lock(terminal_id):
                terminal = terminal_service.get_terminal(terminal_id)
                if terminal.get("status") != "waiting_user_answer":
                    return {"answers": []}
                # In this call only: no thread waits for the turn, but after a hang it goes
                # before those who only look, as the answer itself does.
                only_looking.set(True)
                answer_wanted.set(True)
                output = terminal_service.get_output(terminal_id)
                return {
                    "answers": prompt_chip_answers(terminal.get("provider", ""), output),
                    "prompt_digest": _prompt_digest(terminal, output),
                    "server_run_id": _prompt_answer_server_run_id,
                }

        give_up = time.monotonic() + _TURN_WAIT_S
        while True:
            try:
                return await asyncio.to_thread(read_options)
            except HistoryUnavailableError:
                # Without a mark the terminal is only busy: with another read, or with input.
                if time.monotonic() >= give_up or await asyncio.to_thread(
                    terminal_service.history_unavailable, terminal_id
                ):
                    raise
            await asyncio.sleep(0.5)
    except HistoryUnavailableError:
        raise HTTPException(status_code=503, detail=_ANSWER_UNREAD)
    except (ValueError, TerminalNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to read prompt options: {exc}")


@app.post("/terminals/{terminal_id}/answer")
async def answer_terminal_prompt(
    request: Request,
    terminal_id: TerminalId,
    body: PromptAnswerRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    if (body.answer is None) == (body.key is None):
        raise HTTPException(status_code=400, detail="Specify exactly one of answer or key")
    if body.answer is not None:
        validation_error = validate_answer(body.answer)
        if validation_error:
            raise HTTPException(status_code=400, detail=validation_error)
    if body.key is not None and body.key not in {"Enter", "Escape", "Up", "Down"}:
        raise HTTPException(status_code=400, detail="Invalid prompt key")

    def dispatch() -> Dict:
        with _hold_prompt_answer_lock(terminal_id):
            terminal = terminal_service.get_terminal(terminal_id)
            if terminal.get("history_unavailable"):
                raise HistoryUnavailableError()
            if terminal.get("status") != "waiting_user_answer":
                raise HTTPException(
                    status_code=409, detail="Terminal is not waiting for a user answer"
                )
            generation = terminal.get("status_generation")
            if generation is None or generation != body.status_generation:
                raise HTTPException(status_code=409, detail="The visible prompt has changed")
            if _answered_generations.get(terminal_id) == generation:
                raise HTTPException(status_code=409, detail="This prompt has already been answered")
            if body.prompt_digest is None or body.server_run_id is None:
                raise HTTPException(status_code=409, detail="The visible prompt has changed")
            output = terminal_service.get_output(terminal_id)
            if (
                body.server_run_id != _prompt_answer_server_run_id
                or body.prompt_digest != _prompt_digest(terminal, output)
            ):
                raise HTTPException(status_code=409, detail="The visible prompt has changed")

            may_have_sent = False

            def send_key(key: str) -> None:
                nonlocal may_have_sent
                try:
                    terminal_service.send_special_key(terminal_id, key)
                except (
                    ValueError,
                    TerminalInputBlockedError,
                    InputNotSentError,
                    TerminalRecordCorruptError,  # the row is read before the key is sent
                ):
                    raise
                except Exception:
                    may_have_sent = True
                    raise
                else:
                    may_have_sent = True

            def paste_answer(message: str) -> None:
                nonlocal may_have_sent
                registry = get_plugin_registry(request)
                try:
                    terminal_service.dispatch_input(terminal_id, message, registry=registry)
                except (TerminalInputBlockedError, InputNotSentError, ValueError):
                    raise
                except Exception:
                    may_have_sent = True
                    raise
                else:
                    may_have_sent = True

            committing = body.key not in {"Up", "Down"}
            try:
                if body.key is not None:
                    send_key(body.key)
                    result = {
                        "success": True,
                        "terminal_id": terminal_id,
                        "message": "Prompt key delivered.",
                    }
                else:
                    assert body.answer is not None
                    if terminal.get("provider") not in {"hermes", "codex"}:
                        raise UnsupportedPromptAnswerError("unsupported_prompt_answer")
                    result = dispatch_http_prompt_chip(
                        terminal_id,
                        body.answer,
                        terminal.get("provider", ""),
                        output,
                        send_key,
                        paste_answer,
                    )
            except Exception:
                if committing and may_have_sent:
                    _answered_generations[terminal_id] = generation
                raise
            if committing:
                _answered_generations[terminal_id] = generation
            return result

    try:
        return await asyncio.to_thread(dispatch)
    except HTTPException:
        raise
    except UnsupportedPromptAnswerError:
        raise HTTPException(status_code=422, detail={"kind": "unsupported_prompt_answer"})
    except HermesNumberedAnswerUnavailableError as exc:
        raise HTTPException(
            status_code=422,
            detail={"kind": "hermes_numbered_answer_unavailable", "message": str(exc)},
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except TerminalNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except HistoryUnavailableError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_HISTORY_REFUSAL)
    except TerminalInputBlockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to answer prompt: {exc}")


@app.post("/terminals/{terminal_id}/input")
async def send_terminal_input(
    request: Request,
    terminal_id: TerminalId,
    message: str,
    sender_id: Optional[str] = None,
    orchestration_type: Optional[OrchestrationType] = None,
    refuse_if_waiting: bool = False,
    allow_failed_turn: bool = False,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Paste a message into a terminal and name the turn it starts.

    ``dispatch_boundary`` is ``status_monitor.output_generation()`` sampled inside
    the dispatch, after the monitor is armed and the rolling buffer cleared but
    before any key reaches the pane. It counts output that changed the screen, in the
    same units as ``status_generation`` and the ``output_generation`` on
    ``GET /terminals/{id}``. A client that must know whether a later
    reading describes THIS send compares it against the ``status_generation`` on
    ``GET /terminals/{id}``: only a status earned at a strictly greater generation
    is evidence for this turn. Without it a caller cannot distinguish the previous
    turn's COMPLETED, still latched because ``notify_input_sent`` deliberately
    leaves ``_last_status`` alone, from this turn finishing — the #735/#407 defect.

    ``success`` is unchanged and still first in the body, so existing clients that
    read only that key are unaffected.

    ``allow_failed_turn`` is for a person's direct send, such as the web dashboard's:
    a terminal in ERROR then takes the message if its CLI reported a failed turn and
    still runs. An agent-side caller must not set it. It has no effect together with
    ``orchestration_type`` or ``sender_id``.
    """
    try:
        # dispatch_input is blocking tmux I/O (bracketed paste + key sends). Run it
        # off the event loop so a slow tmux call can't freeze every other
        # request — including /health and concurrent assign/handoff. Same
        # hazard class as issue #382 (only fixed for DELETE /sessions there).
        #
        # Called instead of the ``send_input`` bool wrapper purely to keep the
        # boundary it computes; the behaviour is identical.
        #
        # No orchestration type does not mean a person: agent-side clients post untagged
        # too, so the caller must also ask. A sender is an agent (answer_user_prompt sends
        # one without a type). Assign and handoff stay refused (#2132).
        allow_failed_turn = allow_failed_turn and orchestration_type is None and sender_id is None
        if refuse_if_waiting:
            boundary: Optional[int] = await asyncio.to_thread(
                terminal_service.dispatch_input,
                terminal_id,
                message,
                registry=get_plugin_registry(request),
                sender_id=sender_id,
                orchestration_type=orchestration_type,
                refuse_if_waiting=True,
                allow_failed_turn=allow_failed_turn,
            )
        else:
            boundary = await asyncio.to_thread(
                terminal_service.dispatch_input,
                terminal_id,
                message,
                registry=get_plugin_registry(request),
                sender_id=sender_id,
                orchestration_type=orchestration_type,
                allow_failed_turn=allow_failed_turn,
            )
        # Event-inbox backends (herdr) never advance the output generation, so
        # dispatch_input's boundary is always the meaningless int 0 for them —
        # naming it would make the CLI skip its 3-second grace sleep while
        # GET /terminals/{id}'s status_generation (None, for the same reason)
        # never engages the poll gate either. Report no boundary at all.
        if get_backend().supports_event_inbox():
            boundary = None
        return {"success": True, "dispatch_boundary": boundary}
    except HistoryUnavailableError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_HISTORY_REFUSAL)
    except TerminalInputBlockedError as e:
        if refuse_if_waiting and e.reason == TerminalInputBlockedReason.WAITING_USER_ANSWER:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"kind": "terminal_waiting_for_answer", "message": str(e)},
            )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to send input: {str(e)}",
        )


@app.post("/terminals/{terminal_id}/key")
async def send_terminal_key(
    terminal_id: TerminalId,
    key: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Send a tmux special key to a terminal."""
    if not TMUX_KEY_PATTERN.fullmatch(key):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Invalid tmux key name. Allowed keys are arrow keys, Enter, Tab, "
                "Escape, Space, single alphanumeric keys, and C-/M-/S- modifier combos."
            ),
        )

    try:
        # Blocking tmux send-keys — off the loop.
        success = await asyncio.to_thread(terminal_service.send_special_key, terminal_id, key)
        return {"success": success}
    except HistoryUnavailableError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_HISTORY_REFUSAL)
    except TerminalInputBlockedError as e:
        # send_special_key carries typed text (#1074), so it is refused
        # the same way /input is: a conflict with the terminal's state, not a
        # server fault.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to send key: {str(e)}",
        )


@app.get("/terminals/{terminal_id}/output", response_model=TerminalOutputResponse)
async def get_terminal_output(
    terminal_id: TerminalId,
    mode: OutputMode = OutputMode.FULL,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> TerminalOutputResponse:
    try:
        # get_output does a blocking tmux capture-pane plus provider regex
        # extraction over the scrollback — run it off the loop so a large
        # transcript can't stall the whole server.
        only_looking.set(True)  # in this request only: no thread waits for a busy terminal
        give_up = time.monotonic() + _TURN_WAIT_S
        while True:
            try:
                output = await asyncio.to_thread(terminal_service.get_output, terminal_id, mode)
                break
            except HistoryUnavailableError:
                if mode == OutputMode.FULL:
                    output = await asyncio.to_thread(
                        terminal_service.screen_only_output, terminal_id
                    )
                    break
                if time.monotonic() >= give_up:
                    raise
            await asyncio.sleep(0.5)
        return TerminalOutputResponse(output=output, mode=mode)
    except HistoryUnavailableError:
        # A screen is not the agent's answer, so the caller asks again.
        raise HTTPException(status_code=503, detail=_ANSWER_UNREAD)
    except OutputExtractionError as e:
        # Ordered before the ValueError arm it subclasses, same as run_step: the
        # terminal and the route both resolved -- only the response marker was
        # missing from the scrollback -- so this is a server-side extraction
        # failure, not a bad terminal reference. Keep it a 500, not a 404
        # (issue #570), with a plain-string detail. Unlike run-step, which since
        # issue #1261 sends a structured ``extraction_failed`` detail, this route
        # has no worker to name.
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get output: {str(e)}",
        )


@app.get("/terminals/{terminal_id}/output/range", response_model=TerminalOutputRange)
async def get_terminal_output_range(
    terminal_id: TerminalId,
    offset: int = Query(ge=0, description="Byte offset into the append-only terminal log"),
    length: int = Query(
        ge=1,
        le=TERMINAL_RANGE_MAX_LENGTH,
        description=f"Bytes to read (capped at {TERMINAL_RANGE_MAX_LENGTH})",
    ),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> TerminalOutputRange:
    """Read an exact byte range from a terminal's on-disk log (U5 / #504, FR-4.3).

    A SEPARATE read path from ``GET /terminals/{id}/output`` (the rolling
    buffer/tail): this ranges over the append-only ``{id}.log`` so playback can
    fetch the output produced around a selected event (FR-7.3). A valid terminal
    that has not logged anything yet returns 200 with empty ``data`` so playback
    degrades gracefully (BR-4), rather than 404.

    Scope-gated: this route returns raw terminal log bytes, the same payload
    class as the run read routes gated alongside it. Its only caller is this
    repo's own web UI, so adding the gate breaks nothing. The sibling
    ``GET /terminals/{id}/output`` — which returns the rolling transcript — is
    gated with the same read tier, so both output read paths enforce
    ``require_any_scope(READ, WRITE, ADMIN)`` when auth is enabled.
    """
    try:
        # Reads a byte slice off disk — run it off the loop so a large range
        # can't stall the server.
        data = await asyncio.to_thread(
            terminal_service.read_output_range, terminal_id, offset, length
        )
        return TerminalOutputRange(terminal_id=terminal_id, offset=offset, length=length, data=data)
    except ValueError as e:
        # Malformed id / negative offset — a caller error, not a missing log.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        # A genuine file I/O failure surfaced by read_output_range (BR-4): report
        # it rather than masking a real fault as empty output.
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to read output range: {str(e)}",
        )


@app.post("/terminals/{terminal_id}/reattach")
async def reattach_terminal(
    terminal_id: TerminalId,
    adopt: bool = False,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Re-attach a live terminal's output pipeline without restarting the server (#663).

    For a terminal whose window survived (or was recreated by an operator)
    but whose FIFO reader / ``pipe-pane`` is gone: status then stays UNKNOWN
    and inbox messages to it stay pending. ``adopt=true`` stamps the terminal
    id on a recreated window that carries none. 409 when the re-attach is
    refused (no pipe-pane backend, ineligible row, unprovable identity).
    """
    try:
        return await asyncio.to_thread(
            lambda: terminal_service.reattach_terminal(terminal_id, adopt=adopt)
        )
    except TerminalReattachError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to re-attach terminal: {str(e)}",
        )


@app.post("/terminals/{terminal_id}/exit")
async def exit_terminal(
    terminal_id: TerminalId,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Send provider-specific exit command to terminal."""
    try:
        # Blocking tmux I/O — off the loop.
        await asyncio.to_thread(terminal_service.exit_terminal_cli, terminal_id)
        return {"success": True}
    except TerminalInputBlockedError as e:
        # A text exit command (e.g. "/exit") goes through dispatch_input, which
        # refuses a terminal CAO does not trust (#1074) the same way /input
        # does. That is a conflict with the terminal's state, not a server
        # fault -- matching the 409 POST /terminals/{id}/input already returns.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to exit terminal: {str(e)}",
        )


def _schedule_elastic_terminal_ended(
    background_tasks: BackgroundTasks,
    terminal_id: str,
    *,
    teardown: bool,
    reuse_terminal_id: Optional[str],
) -> None:
    if teardown and reuse_terminal_id is None:
        background_tasks.add_task(_notify_elastic_terminal_ended, terminal_id)


async def _record_job_state(job_id: Optional[str], state: str, **fields: Any) -> None:
    """Best-effort ``handoff_results`` write for a run-step call (issue #447).

    No-op when the caller supplied no ``job_id`` — durability is opt-in, so a
    request without one behaves exactly as it did before this existed. A write
    failure is logged and swallowed: durability bookkeeping must never turn a
    step's own outcome into a different one.

    EVERY terminal exit of ``run_step`` that can follow the ``state="running"``
    write must reach this, or the job is stranded at "running" until the
    retention sweep deletes the row and a caller polling
    ``GET /handoff-results`` after a transport timeout never learns the step
    ended (PR #453 review, blocking). A new ``except`` arm on that route is
    incomplete without a call here.

    Off the loop for the same reason ``run_agent_step``'s completed-write is
    (PR #453 review nit): the write is SQLite I/O, and the handler is async.

    MODULE-LEVEL ON PURPOSE, not nested in ``run_step`` beside ``_settle_step``:
    every arm that persists needs the same guard, and inlining it nine times
    would both duplicate it and spend the route body's ``logger``-call budget
    that ``run-step-replay-branch`` SR-7 pins to the two step-bookkeeping
    guards. Nothing here closes over request state, so there is no reason for it
    to live inside the route.
    """
    if not job_id:
        return
    try:
        await asyncio.to_thread(upsert_handoff_result, job_id, state, **fields)
    except Exception as exc:  # noqa: BLE001 — durability is best-effort; never fail the step
        # PREFIX ONLY, never the whole id (PR #453 review finding 4): job_id is the
        # SOLE retrieval capability for a row that can carry worker prompts and
        # output, so a full id in the server log escalates any log reader to that
        # worker's result. Eight hex chars is enough to correlate this line with a
        # job_id its legitimate holder already has, and 96 bits short of guessing one.
        #
        # EXCEPTION CLASS NAME ONLY -- no ``exc_info``, no ``str(exc)``. A
        # SQLAlchemy DBAPI error stringifies its bound parameters
        # (``[parameters: ('<job_id>', 'running', ...)]``), so either one would
        # reprint in full the id the line above deliberately truncates, defeating
        # the whole point of the prefix. The class name still separates the cases
        # an operator acts on differently (OperationalError = locked/unwritable DB,
        # IntegrityError = key collision) without echoing any row content.
        logger.warning(
            "run_step: failed to persist job_id_prefix=%s as %s (%s)",
            job_id[:8],
            state,
            type(exc).__name__,
        )


@app.post(
    TERMINALS_RUN_STEP_ROUTE,
    response_model=RunStepResponse,
    # This drops the two #1225 keep fields when unset, so every response body without
    # a keep stays byte-identical to the one before #1225; ``waited_seconds`` drops
    # the same way, so a waiting-unaware caller's body is unchanged too.
    # ``terminal_id`` can be None only on a replay, and the replay branch builds its
    # own body to keep it as null.
    response_model_exclude_none=True,
    summary="Run one agent step (shared substrate)",
    description=(
        "Failure contract: a non-2xx body is a structured object "
        "`{message, kind, terminal_id}`. **`kind` is authoritative** — "
        '`kind="error"` means the worker CRASHED (terminal reached ERROR), '
        '`kind="timeout"` means the completion budget or cumulative user-wait cap '
        'was reached, `kind="provider_error"` means '
        "the provider refused in band (the CLI exited cleanly with an error "
        'payload sitting where the answer belongs), and `kind="produces_failed"` means '
        "a file declared in `produces` is missing, empty or unchanged, or could not be checked. "
        "The HTTP status mirrors `kind` (502 = crashed, provider refusal or failed file "
        "check, 504 = completion or waiting timeout) for "
        "transport-layer consumers, but a caller MUST branch on `kind`, not the "
        "status code. `terminal_id` names the step's terminal and can be null (read it as a "
        "field; never regex-scrape `message`). After `provider_error` and `produces_failed` "
        "the server has already tried to delete a terminal that the step created, unless the "
        "request set `teardown` to false. A reused terminal is never deleted."
    ),
)
async def run_step(
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    body: RunStepRequest,
    # Issue #829: this is the ONE route that also accepts a run token, the
    # credential of a script-tier workflow run (``security/run_tokens.py``).
    # ``caller`` and ``_scopes`` come from one resolution of the bearer: FastAPI
    # calls ``get_run_step_caller`` once per request.
    caller: RunStepCaller = Depends(get_run_step_caller),
    _scopes: List[str] = Depends(
        require_any_scope(SCOPE_WRITE, SCOPE_ADMIN, scopes_from=get_run_step_scopes)
    ),
) -> RunStepResponse | JSONResponse:
    """Run a single agent step through the shared substrate (N0, #312).

    This is the combined server-side endpoint both step callers converge on:
    the handoff MCP client reaches it over HTTP (one call replacing its former
    six granular round-trips); the run engine (N5) calls ``run_agent_step``
    directly in-process and never round-trips here (single-seam rule, ADR-3).

    The handler body is ``await run_agent_step(...)``. Domain failures from the
    substrate are mapped to ``HTTPException`` at this boundary (project Mandated
    boundary-map rule).

    Failure contract (the future engine caller depends on this, so it is spelled
    out, not just inferable from the handler):

    - A failed step returns a STRUCTURED detail object
      ``{"message": str, "kind": "timeout"|"error"|"provider_error"|"produces_failed",
      "terminal_id": str|None}``.
    - ``kind`` is the AUTHORITATIVE discriminator. ``kind="error"`` => the worker
      CRASHED (the terminal reached ``TerminalStatus.ERROR``); ``kind="timeout"``
      => the readiness, completion, or cumulative user-wait budget elapsed;
      ``kind="provider_error"`` => the provider refused in band (issue #638: a
      model/API error printed where the model's answer belongs);
      ``kind="produces_failed"`` => a file in ``produces`` is missing, empty or
      unchanged, or could not be checked (issue #639). The HTTP status
      is derived FROM ``kind`` (``timeout`` -> 504 Gateway Timeout, the others ->
      502 Bad Gateway) as a convenience for transport-layer
      consumers — a client that can read the body MUST branch on ``kind``, not the
      status code.
    - ``terminal_id`` names the terminal the step ran on (when known) so a
      caller can report/clean it up without regex-scraping ``message``. After
      ``provider_error`` and ``produces_failed`` the server has already tried to delete
      a terminal that the step created, unless the request set ``teardown=False``. A
      reused terminal is never deleted.
    - An output-extraction failure (the step ran on a known worker, but no
      usable answer could be read from it) -> 500 with the structured detail
      ``{"message": str, "kind": "extraction_failed", "terminal_id": str|None}``
      (issue #1261). ``terminal_id`` names that worker. ``"terminal_kept": True`` is
      added if the worker stays because its answer can be read later.
    - A bad terminal reference -> 404; any other unclassified failure (the
      catch-all) -> 500 (plain-string detail, no ``kind``, no worker known —
      these are not step-execution outcomes). A client never reads a terminal
      id out of a 5xx message.

    The plugin registry is threaded so teardown's ``post_kill_terminal`` hooks
    fire (parity with the DELETE endpoint).

    Durability (issue #447): when the caller supplies a ``job_id``, the handler
    records state="running" at request start. On success, ``run_agent_step``
    itself persists state="completed" BETWEEN extraction and teardown (not
    here, and not after it returns) — the terminal being torn down is the only
    other place the result lives, so persistence must land before that
    happens, not merely before the HTTP response. On failure, this handler
    persists state="error". A caller that misses the response due to an
    MCP-transport timeout can retrieve the result via
    ``GET /handoff-results/{job_id}`` at any point thereafter. Requests without
    a ``job_id`` behave exactly as before (no persistence overhead).
    """
    job_id = body.job_id  # None when the caller omits it (backward-compatible)
    if body.memory_pack is not None and body.reuse_terminal_id is not None:
        raise HTTPException(
            status_code=400, detail="memory_pack cannot be combined with reuse_terminal_id"
        )
    if body.memory_pack is not None:
        from cli_agent_orchestrator.services.memory_briefing import check_memory_pack

        try:
            check_memory_pack(body.memory_pack)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    # Issue #829: a run token serves its own run and nothing else. The request
    # must name the run and generation the token was minted for; a request that
    # names another run, another generation or no run at all (a plain handoff)
    # is refused before any state is read or written. The generation fence and
    # the live-record check below then run as for every script-tier call,
    # because both keys are now known to be present.
    #
    # On a request, FastAPI has resolved ``caller`` or already answered 401. A
    # direct in-process call of this function (no request, so no bearer to
    # check) leaves it as the unresolved ``Depends`` default, like ``_scopes``,
    # and has no grant.
    run_grant = caller.run_grant if isinstance(caller, RunStepCaller) else None
    if run_grant is not None:
        claimed = body.env_vars or {}
        if (
            claimed.get("CAO_WORKFLOW_RUN_ID") != run_grant.run_id
            or claimed.get("CAO_WORKFLOW_GENERATION") != run_grant.generation
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "run token is bound to one workflow run and generation; the request "
                    "must carry that CAO_WORKFLOW_RUN_ID and CAO_WORKFLOW_GENERATION"
                ),
            )
        # The token also fixes WHO is calling: the run's own starter, recorded
        # on the live record when the run began. ``caller_id`` in the body is an
        # assertion, and ``create_terminal`` bounds a new terminal by it ahead
        # of the run's recorded starter, so a script could otherwise name a
        # terminal with a wider delegation ceiling and launch its step under
        # that ceiling, with that terminal as the step's supervisor. Under a run
        # token it may only repeat the recorded starter. The handoff-only fields
        # are refused too: a script step is not a handoff, and none of them is
        # sent by the ``cao_workflow`` package.
        from cli_agent_orchestrator.services.script_runner import (
            fields_refused_under_run_token,
        )

        refused = fields_refused_under_run_token(
            run_grant.run_id,
            caller_id=body.caller_id,
            caller_ceiling=body.caller_ceiling,
            handoff_fields={
                "orchestration_type": body.orchestration_type,
                "delegation_message": body.delegation_message,
                "claim_id": body.claim_id,
                "job_id": body.job_id,
            },
        )
        if refused:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "run token serves its own run's steps only; the request must not set "
                    + ", ".join(refused)
                ),
            )

    # BR-31: for a script-tier run-step call, record the live terminal into the
    # shared ScriptRunRecord's step_states as soon as it exists, so U4's orphan sweep
    # can tear it down if the subprocess dies mid-call. No-op for YAML/handoff
    # callers (no run/step env or no script record in the registry).
    from cli_agent_orchestrator.services import (
        ephemeral_service,
        script_runner,
        step_replay,
        workflow_service,
    )
    from cli_agent_orchestrator.services.launch_guard import PlanInputsChangedError
    from cli_agent_orchestrator.services.script_runner import (
        OrphanedScriptRunError,
        make_step_terminal_recorder,
        record_step_completion,
        record_step_replay,
        require_live_script_run,
        step_delegating_terminal_id,
    )
    from cli_agent_orchestrator.services.step_fingerprint import StepCallFields, compute
    from cli_agent_orchestrator.services.workflow_errors import (
        RecoveryDecisionRequired,
        ReplayDivergenceError,
    )
    from cli_agent_orchestrator.services.workflow_service import StaleGenerationError

    agent_key: Optional[str] = None
    if body.agent_spec is not None:
        try:
            spec = ephemeral_service.validate_shape(body.agent_spec)
        except EphemeralPolicyError as error:
            raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from None
        agent_key = (
            "ephemeral:" + hashlib.sha256(ephemeral_service.canonical_spec_bytes(spec)).hexdigest()
        )

    # Issue #583, unit ``settlement-rewire``: the recorder now also publishes the
    # step's call fingerprint (computed inside ``run_agent_step``, in the one window
    # BR-5 permits) and writes the durable RUNNING row — on BOTH the create and the
    # reuse path, which is why it is no longer named for terminal creation (BR-3/BR-4).
    on_step_terminal_ready = make_step_terminal_recorder(body.env_vars)
    # Its companion: the recorder above seeds a step RUNNING when its terminal
    # appears, but nothing transitions it — so a completed script run would report
    # every step frozen at running/attempts=0/output=null. ``on_step_settled``
    # transitions the shared ScriptRunRecord's step RUNNING->COMPLETED on success
    # (or ->FAILED on a StepExecutionError), matching the YAML tier, and settles the
    # durable row in ONE write carrying the result envelope, the redacted+bounded
    # output and error. No-op for YAML/handoff callers (same guard as the recorder).
    # Settling is best-effort: it must never turn a successful step into an HTTP
    # error, so ``_settle_step`` swallows + logs any bookkeeping failure.
    on_step_settled = record_step_completion(body.env_vars)
    # The terminal THIS request's step runs in, from its own ready hook. Rule 2 of
    # step_replay runs a ``running`` step again when its recovery policy permits
    # re-execution, so two requests can share one ``StepRunState``. A settle names
    # its own request's terminal, never the latest one on that shared state.
    request_terminal_id: Optional[str] = None

    def _on_step_terminal_ready(terminal_id: str, call_fingerprint: str) -> None:
        nonlocal request_terminal_id
        request_terminal_id = terminal_id
        if on_step_terminal_ready is not None:
            on_step_terminal_ready(terminal_id, call_fingerprint)

    def _settle_step(
        terminal_id: Optional[str],
        error: Optional[str],
        last_message: Optional[str] = None,
        response_status: Optional[str] = None,
        error_kind: Optional[str] = None,
        waited_seconds: Optional[float] = None,
    ) -> None:
        # ``last_message`` is the step's own text result and defaults to None because
        # every FAILURE arm below has none to give: the step never produced one. Only
        # the success arm passes it, and it is what the durable result envelope is
        # built from — an envelope built without it would satisfy FR-4 guard 1's
        # letter (a settled row DOES carry an envelope) while leaving every future
        # replay serving an empty result.
        if on_step_settled is None:
            return
        if terminal_id is None:
            terminal_id = request_terminal_id
        try:
            on_step_settled(
                terminal_id, error, last_message, response_status, error_kind, waited_seconds
            )
        except Exception:  # noqa: BLE001 — step bookkeeping is best-effort; never fail the step
            logger.warning("run_step: script step completion bookkeeping failed", exc_info=True)

    # The THIRD sibling of the two callbacks above, called on the REPLAY arm only (PR #628
    # review, Copilot F4). The replay branch returns before ``run_agent_step``, so neither
    # callback above fires — correct, and the only way to create no terminal and write no
    # durable row (BR-4) — but ``_finalize`` builds ``WorkflowRunResult.steps`` from
    # ``ScriptRunRecord.step_states`` ALONE and ``resume_script_run`` rebuilds that map empty,
    # so a fully replayed resume reported ``steps=[]`` while every journal row was intact.
    # This records the step IN MEMORY, hydrated from its durable row; it writes nothing, so
    # BR-4 is unchanged. Same guard as its siblings — None for every non-script-tier call.
    on_step_replayed = record_step_replay(body.env_vars)

    def _record_replayed_step() -> None:
        if on_step_replayed is None:
            return
        try:
            on_step_replayed()
        except Exception:  # noqa: BLE001 — bookkeeping is best-effort; never fail the step
            # A reporting loss (the step is absent from the run's step list), never a failed
            # step: nothing ran, and there is a correct stored result to hand back regardless.
            logger.warning("run_step: script step replay bookkeeping failed", exc_info=True)

    # The generation fence (ADR-9 anti-double-drive, DR-5): a script run-step call
    # carrying BOTH CAO_WORKFLOW_RUN_ID and CAO_WORKFLOW_GENERATION must be checked
    # against the run's current journaled generation BEFORE dispatch — a resume or
    # cancel bumps the generation, and a reparented predecessor subprocess's late
    # calls must be fenced out rather than allowed to run.
    env_vars = body.env_vars or {}
    fence_run_id = env_vars.get("CAO_WORKFLOW_RUN_ID")
    fence_generation = env_vars.get("CAO_WORKFLOW_GENERATION")
    if fence_run_id is not None and fence_generation is not None:
        try:
            workflow_service.check_generation(fence_run_id, fence_generation)
        except StaleGenerationError as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"run '{fence_run_id}': {e}",
            )
        except KeyError as e:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
        # A script-tier run id that names NO live record is an orphan: the server
        # restarted and the in-memory caller binding went with it, while the
        # script subprocess (a plain child) kept running and its generation still
        # matches the journal. Launching its step would take the operator branch
        # unbounded, so refuse; `cao workflow resume` re-binds the run to the
        # journaled caller and re-drives it.
        try:
            require_live_script_run(fence_run_id)
        except OrphanedScriptRunError as e:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))

    # Mark the job as in-progress before the long-running substrate starts.
    # This is best-effort; a failure here must not block execution. Placed
    # AFTER the generation fence above so a fenced-out (stale-generation)
    # call never leaves a job_id stuck at "running" with no terminal state.
    await _record_job_state(job_id, "running")

    # ---- issue #583, unit ``run-step-replay-branch``: the replay branch ----------
    #
    # THE BRANCH ENGAGES FOR SCRIPT-TIER CALLS ONLY (BR-2/SR-5): both
    # CAO_WORKFLOW_RUN_ID and CAO_WORKFLOW_STEP_ID present AND a live
    # ``ScriptRunRecord`` in the registry. That last term is not re-implemented
    # here — ``make_step_terminal_recorder`` returns None on exactly that
    # condition, so ``on_step_terminal_ready is not None`` IS the callbacks' own
    # guard rather than a second copy of it that could drift from them. YAML and
    # handoff callers therefore reach no gate call at all, which is a security
    # property as much as a compatibility one: no other tier can be handed a
    # script run's stored result.
    replay_run_id = env_vars.get("CAO_WORKFLOW_RUN_ID")
    replay_step_id = env_vars.get("CAO_WORKFLOW_STEP_ID")

    # The three values the gate needs, or None for a non-script-tier call. They
    # travel as ONE optional triple rather than three separate Optionals so the
    # tier test exists in one place and the branch below cannot be reached with a
    # half-populated context.
    replay_context: Optional[Tuple[str, str, str]] = None

    # BR-10/TD-1: the effective working directory is resolved HERE, and the
    # resolved value is what both the fingerprint and ``run_agent_step`` receive.
    # For every non-script-tier call this stays the posted value and
    # ``run_agent_step`` resolves exactly as it always did — no behaviour change.
    step_working_directory = body.working_directory
    if step_working_directory is None and body.caller_id is None:
        step_working_directory = script_runner.run_root_for(body.env_vars)
    effective_working_directory = step_working_directory
    if replay_run_id and replay_step_id and on_step_terminal_ready is not None:
        effective_working_directory = await resolve_effective_working_directory(
            step_working_directory, body.caller_id
        )
        # TD-2: the SAME ``compute`` over the SAME effective directory that
        # ``settlement-rewire`` hashed and ``begin_step`` stored. That is what makes
        # the gate's comparison meaningful. Computing from the POSTED
        # ``working_directory`` instead would not match the stored value, so rule 6
        # would fire and every ``caller_id``-inherited step would get a false
        # ``DIVERGED`` — a bug, not a trade-off (BR-10).
        replay_context = (
            replay_run_id,
            replay_step_id,
            compute(
                StepCallFields(
                    provider=body.provider,
                    agent=cast(str, agent_key if agent_key is not None else body.agent),
                    prompt=body.prompt,
                    model=body.model,
                    # ``StepCallFields.engine`` is the enum's ``value`` by contract —
                    # the CALLER normalises, mirroring ``run_agent_step``.
                    engine=(
                        body.engine.value if isinstance(body.engine, KiroEngine) else body.engine
                    ),
                    allowed_tools=(
                        None if body.allowed_tools is None else tuple(body.allowed_tools)
                    ),
                    effective_working_directory=effective_working_directory,
                    use_worktree=body.use_worktree,
                    # DERIVED, never the raw id (``step-fingerprint`` BR-6). Always
                    # False on this tier today, because ``env_vars`` with a
                    # ``reuse_terminal_id`` is already a 422 — computed rather than
                    # hardcoded so it stays correct if that ever changes.
                    reused_terminal=body.reuse_terminal_id is not None,
                    timeout=body.timeout,
                    timeout_excludes_waiting=body.timeout_excludes_waiting,
                    max_waiting=body.max_waiting,
                    produces=tuple(body.produces or ()),
                )
            ),
        )

    launch_plan: LaunchPlan | None = None
    try:
        if body.agent_spec is not None:
            from cli_agent_orchestrator.models.workflow_runtime import RunState

            if body.model is not None:
                raise EphemeralPolicyError(
                    "model_override_not_allowed", "set model_tier in the spec"
                )
            declared_step = script_runner.script_step_of(body.env_vars)
            if (
                declared_step is None
                or script_runner.run_registry[declared_step[0]].state != RunState.RUNNING
            ):
                raise EphemeralPolicyError("agent_spec_requires_script_step")
        # The branch sits AFTER the generation fence and BEFORE ``run_agent_step``,
        # and both directions are load-bearing (BR-1). After the fence: a
        # stale-generation zombie must get the fence's 409 rather than a cached
        # result. Before ``run_agent_step``: not entering it is the only way to
        # create no terminal, fire no callback and write no durable row (BR-4).
        #
        # It sits INSIDE this ``try`` for one reason (BR-9/SR-8): a database failure
        # inside ``decide`` must reach the EXISTING 500 arm below and must never fall
        # through to execution. An unreadable journal degrading to "just run it"
        # re-runs completed work under exactly the conditions FR-1 exists to prevent.
        # ``decide``'s ``ValueError`` precondition (a non-``v2`` fingerprint) is
        # unreachable from here because the fingerprint above came from ``compute``,
        # which only ever emits ``v2:``.
        #
        # The two halting verdicts are raised as ``workflow-errors``' two exception
        # types and mapped in two dedicated ``except`` arms rather than raised as
        # ``HTTPException`` here: ``HTTPException`` IS an ``Exception``, so a 409
        # raised in this block would be swallowed by the ``except Exception`` arm,
        # returned as a 500, and — worse — would settle a step that never ran.
        if replay_context is not None:
            decide_run_id, decide_step_id, call_fingerprint = replay_context
            decision = step_replay.decide(
                decide_run_id, decide_step_id, call_fingerprint, body.recovery
            )
            if decision.verdict is step_replay.ReplayVerdict.REPLAY:
                # FR-1. The envelope is returned VERBATIM (SR-3): it was redacted and
                # then bounded by ``build_envelope`` before it reached SQLite, and a
                # second redaction pass could match its own ``[REDACTED:<name>]``
                # marker. Reading ``result_json`` raw would bypass that pipeline
                # entirely; ``decision.envelope`` is the only sanctioned payload.
                envelope = decision.envelope
                if envelope is None:  # pragma: no cover — see comment
                    # Unreachable: ``ReplayDecision.envelope`` is set iff the verdict
                    # is REPLAY and ``decide`` is its only construction site
                    # (``replay-gate`` BR-6). Raised rather than executed, because
                    # falling through here would re-run a completed step.
                    raise RuntimeError(
                        f"step '{decide_step_id}': the replay gate returned REPLAY "
                        f"with no result envelope"
                    )
                # Make the replayed step visible in the run's step list before answering
                # (F4). In memory only — no terminal, no journal write, so BR-4 holds. Before
                # the return rather than after it for the obvious reason, and best-effort so a
                # bookkeeping failure cannot turn a correct replay into an HTTP error.
                _record_replayed_step()
                # ``replayed=True`` is the mitigation for the dead id (SR-4): the
                # terminal named here no longer exists, and the flag is the only
                # thing that stops a consumer probing it. The id is None when the
                # stored attempt failed before its terminal existed (a ``skip``
                # decision replays such a failure), and the response then names no
                # terminal rather than an invented one. The body is built here
                # because ``response_model_exclude_none`` would drop a None id, and
                # the field is required: the shim reads it by indexing.
                replay = RunStepResponse(
                    terminal_id=envelope.terminal_id,
                    last_message=envelope.last_message,
                    status=envelope.status,
                    replayed=True,
                    waited_seconds=(
                        envelope.waited_seconds if body.timeout_excludes_waiting else None
                    ),
                )
                return JSONResponse(
                    content={
                        "terminal_id": None,
                        **replay.model_dump(mode="json", exclude_none=True),
                    }
                )
            if decision.verdict is step_replay.ReplayVerdict.DIVERGED:
                # FR-3's surfacing. NO fingerprint travels with it, and none can be
                # added later (SR-2): only a digest is persisted, and
                # ``step-fingerprint``'s SR-2 forbids echoing a digest into a message,
                # a log or an exception — a 409 body is the most exposed of the three.
                raise ReplayDivergenceError(step_id=decide_step_id, reason=decision.reason)
            if decision.verdict is step_replay.ReplayVerdict.DECISION_REQUIRED:
                # FR-7's surfacing. ``rule`` is set iff the verdict is
                # DECISION_REQUIRED (``replay-gate`` BR-6), and this is where it
                # reaches a human: without it an operator cannot tell which of six
                # conditions halted the run.
                halt_rule = decision.rule
                if halt_rule is None:  # pragma: no cover — see comment
                    # Unreachable for the same reason as the envelope guard above.
                    raise RuntimeError(
                        f"step '{decide_step_id}': the replay gate returned "
                        f"DECISION_REQUIRED with no halting rule"
                    )
                raise RecoveryDecisionRequired(
                    step_id=decide_step_id, rule=halt_rule, reason=decision.reason
                )
            # EXECUTE falls through — the step runs normally.

        owner = launch_owner("run_step", body)
        if (
            body.agent_spec is None
            and body.reuse_terminal_id is None
            and (body.orchestration_type is not None or owner == WORKFLOW_STEP)
        ):
            launch_plan = await _prepare_delegation(
                DelegationRequest(
                    kind="handoff",
                    provider=body.provider,
                    agent_profile=body.agent,
                    model=body.model,
                    message=(
                        body.delegation_message
                        if body.delegation_message is not None
                        else body.prompt
                    ),
                    use_worktree=body.use_worktree,
                    owner=owner,
                    target_kind=profile_source(body.agent),
                ),
                body.claim_id,
                body.caller_id,
            )
        # #1225 phase 1: a handoff's worker may be kept instead of torn down. Only
        # the shape the handoff MCP tool sends qualifies -- a fresh terminal, a
        # handoff delegation with a recorded caller on THIS node, no workflow
        # identity -- so workflow steps, reuse calls and remote handoffs (which
        # carry no caller_id) keep their teardown. The hook runs at the success
        # teardown only; whether to keep is decided there, by the setting.
        keep_outcomes: List[keep_service.KeepOutcome] = []
        keep_hook: Optional[Callable[[str], bool]] = None
        if (
            body.teardown
            and body.reuse_terminal_id is None
            and body.orchestration_type == "handoff"
            and body.caller_id is not None
            and not body.env_vars
            and owner == DELEGATION
        ):
            keep_registry = get_plugin_registry(request)

            def _keep_handoff_worker(terminal_id: str) -> bool:
                outcome = keep_service.keep_finished(
                    terminal_id, reason="handoff", registry=keep_registry
                )
                keep_outcomes.append(outcome)
                return outcome.kept

            keep_hook = _keep_handoff_worker

        step_agent = body.agent
        step_provider = body.provider
        step_claim = body.claim_id
        if body.agent_spec is not None:
            assert replay_run_id is not None and replay_step_id is not None
            created = await asyncio.to_thread(
                ephemeral_service.create_ephemeral_agent,
                body.agent_spec,
                body.caller_id,
                workflow_step=(replay_run_id, replay_step_id),
                workflow_provider=body.provider,
            )
            step_agent = created["name"]
            step_provider = created["provider"]
            step_claim = created["claim_id"]
            if ephemeral_service._declares_auto(spec):
                try:
                    policy = ephemeral_service.read_settings()
                    fields = {
                        point: "auto"
                        for point, selected in (
                            ("provider.route", spec.provider),
                            ("model.route", spec.model_tier),
                            ("effort.route", spec.effort),
                        )
                        if selected == "auto"
                    }
                    options = (
                        ProviderOptions(
                            (step_provider,),
                            {step_provider: ephemeral_service.enforcement_label(step_provider)},
                        )
                        if spec.provider == "auto"
                        else None
                    )
                    launch_plan = await prepare_launch(
                        DelegationRequest(
                            kind="handoff",
                            provider=step_provider,
                            agent_profile=step_agent,
                            model=None,
                            message=body.prompt,
                            use_worktree=body.use_worktree,
                            owner=WORKFLOW_STEP,
                            target_kind=TargetKind.EPHEMERAL,
                            field_states=fields,
                            policy=ephemeral_service.policy_bounds(policy),
                            purpose=spec.purpose,
                            description=spec.description,
                            provider_options=options,
                            launch_tier=created["model_tier"],
                            network_granted="web_fetch" in created["effective_tools"],
                        )
                    )
                    if launch_plan is not None:
                        ephemeral_service.record_decided(
                            step_agent, step_claim, launch_plan.record_ids
                        )
                except BaseException:
                    await asyncio.to_thread(ephemeral_service.end_claim, step_agent, step_claim)
                    raise
        try:
            result = await run_agent_step(
                keep_on_success=keep_hook,
                provider=step_provider,
                agent=cast(str, step_agent),
                prompt=body.prompt,
                memory_pack=body.memory_pack,
                description=body.description,
                session_name=body.session_name,
                reuse_terminal_id=body.reuse_terminal_id,
                teardown=body.teardown,
                timeout=body.timeout,
                timeout_excludes_waiting=body.timeout_excludes_waiting,
                max_waiting=body.max_waiting,
                produces=body.produces,
                # BR-10: the ALREADY-RESOLVED directory rides the existing parameter, so
                # ``run_agent_step``'s own ``working_directory is None and caller_id is
                # not None`` guard simply does not fire and the resolution never runs
                # twice. Identical to ``body.working_directory`` for every
                # non-script-tier call.
                working_directory=effective_working_directory,
                caller_id=body.caller_id,
                allowed_tools=body.allowed_tools,
                engine=body.engine,
                registry=get_plugin_registry(request),
                env_vars=body.env_vars,
                on_step_terminal_ready=(
                    _on_step_terminal_ready if on_step_terminal_ready is not None else None
                ),
                model=body.model,
                use_worktree=body.use_worktree,
                job_id=job_id,
                claim_id=step_claim,
                fingerprint_agent=agent_key,
                **_launch_options(launch_plan),
                caller_ceiling=body.caller_ceiling,
                # Script-tier step: bounded by the ceiling of the terminal that started
                # the run, read from the live ScriptRunRecord the generation-fenced run
                # id names (never from anything the script subprocess asserts). None for
                # handoff/YAML/operator callers, whose own paths carry the bound.
                delegating_terminal_id=step_delegating_terminal_id(body.env_vars),
                # A remote handoff becomes ``remote_handoff`` in create_terminal (caller_ceiling).
                spawn_primitive="workflow_step" if owner == WORKFLOW_STEP else "handoff",
            )
        except BaseException:
            if body.agent_spec is not None and step_agent is not None and step_claim is not None:
                await asyncio.to_thread(ephemeral_service.end_claim, step_agent, step_claim)
            raise
        # Success -> transition the script step RUNNING->COMPLETED (no-op for
        # non-script callers). Before building the response so a settle failure
        # is logged, not raised. ``last_message`` is passed here and nowhere else:
        # this is the only arm where the step produced one.
        response_status = (
            result.status.value if hasattr(result.status, "value") else str(result.status)
        )
        waited_seconds = result.waited_seconds if body.timeout_excludes_waiting else None
        _settle_step(
            result.terminal_id,
            None,
            result.last_message,
            response_status,
            waited_seconds=waited_seconds,
        )
        keep_outcome = keep_outcomes[0] if keep_outcomes else keep_service.NOT_APPLICABLE
        _schedule_elastic_terminal_ended(
            background_tasks,
            result.terminal_id,
            # A kept worker has not ended.
            teardown=body.teardown and not keep_outcome.kept,
            reuse_terminal_id=body.reuse_terminal_id,
        )

        # NOTE (issue #447 / PR #453 review): the "completed" persist happens
        # INSIDE run_agent_step, between extraction and teardown — not here.
        # Persisting only after this call returns would run after the terminal
        # (the only other copy of the result) has already been torn down,
        # contradicting the "persist result, then tear down" requirement.
        _set_launch_note(response, launch_plan)
        return RunStepResponse(
            terminal_id=result.terminal_id,
            last_message=result.last_message,
            status=response_status,
            # False for a kept worker: it was not torn down (#1203 / #1225).
            torn_down=result.torn_down,
            memory_briefing=result.memory_briefing,
            memory_written=result.memory_written,
            memory_receipt_error=result.memory_receipt_error,
            waited_seconds=waited_seconds,
            kept_until=keep_outcome.kept_until if keep_outcome.kept else None,
            keep_note=keep_outcome.note,
        )
    except ReplayDivergenceError as e:
        # FR-3's surfacing (BR-6/BR-7, TD-3/TD-4). 409 rather than 502/504 because
        # neither is a worker outcome — NOTHING RAN. ``kind`` is authoritative and
        # three 409s are now reachable from this route (the generation fence's,
        # this, and "decision_required"), so all three must stay distinguishable.
        #
        # TWO ARMS, NEVER ONE, AND NEVER A SHARED HANDLER. ``workflow-errors``' TD-1
        # gave these two exception types no common base SPECIFICALLY so one ``except``
        # cannot collapse two remedies FR-3 and FR-6 exist to keep apart: a divergence
        # is reconciled by a human looking at what changed in the script, a halt by a
        # human authorising a rerun. Parametrising them into one arm would undo that.
        #
        # NO ``rule`` KEY HERE — ``replay-gate`` BR-6 sets ``rule`` only on
        # DECISION_REQUIRED, because a divergence is always the same condition and a
        # constant attribute is the inert-field trap this issue has removed three
        # times. NO FINGERPRINT EITHER, not even truncated (SR-2).
        #
        # The step is NOT settled: it never ran, so there is no outcome to record.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(e), "kind": "diverged", "step_id": e.step_id},
        )
    except RecoveryDecisionRequired as e:
        # FR-7's surfacing — the second of the two arms above. ``rule`` completes a
        # chain three units long: unit 1 built ``HaltRule``, unit 7 put it on
        # ``ReplayDecision`` so the condition could travel, unit 12 consumes it to
        # resolve the halt — and this is where it reaches a HUMAN. Omitting it would
        # leave an operator guessing which of six conditions halted their run.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(e),
                "kind": "decision_required",
                "step_id": e.step_id,
                "rule": e.rule.value,
            },
        )
    except StepExecutionError as e:
        # The step did not complete successfully. Distinguish a worker that
        # CRASHED (kind="error" -> 502 Bad Gateway) from one that RAN LONG
        # (kind="timeout" -> 504 Gateway Timeout) so the caller can tell them
        # apart instead of reporting every failure as a timeout. The detail is a
        # structured object carrying terminal_id, so callers read it as a field
        # rather than regex-scraping the message (the future engine reads it too).
        # Transition the script step RUNNING->FAILED (no-op for non-script callers).
        _settle_step(e.terminal_id, str(e), error_kind=e.kind)
        await _record_job_state(job_id, "error", terminal_id=e.terminal_id, error_message=str(e))
        # issue #638: kind="provider_error" (the upstream refused the call in
        # band) is an UPSTREAM failure — 502, the same class as a crashed worker.
        # Leaving it on the else arm would have reported a provider refusal as
        # 504 Gateway Timeout, which tells the caller to wait longer for a step
        # that will never answer.
        code = (
            status.HTTP_502_BAD_GATEWAY
            if e.kind in ("error", KIND_PROVIDER_ERROR, "produces_failed")
            else status.HTTP_504_GATEWAY_TIMEOUT
        )
        raise HTTPException(
            status_code=code,
            detail={"message": str(e), "kind": e.kind, "terminal_id": e.terminal_id},
        )
    except (TimeoutError, TerminalInputBlockedError) as e:
        # TerminalInputBlockedError (PR #539) is kept a DISTINCT type from
        # TimeoutError rather than collapsed into it, because
        # _schedule_deferred_init's async path genuinely needs to tell
        # "blocked on a recognized user prompt, worker still alive" (leave it
        # running for answer_user_prompt) apart from "generic failure, worker
        # dead" (tear down) -- see terminal_service.py's own
        # _schedule_deferred_init. run_step never goes through that deferred
        # path: run_agent_step calls terminal_service.send_input with no
        # orchestration_type, so the WAITING_USER_ANSWER guard can never fire
        # here. Three producers can: send_input's ERROR-state and bare-shell
        # guards (the provider process has exited), and the Kiro identity gate
        # (#1074) for a reused terminal (reuse_terminal_id): identity_pending,
        # agent_changed (#1135) or init_failed. Nothing was typed in any of them.
        #
        # identity_pending is transient: the same call can succeed later, so it
        # gets its own retryable 409 rather than a timeout. agent_changed is a 409
        # that needs a person first: someone has to switch the agent back.
        # Provisional (#1074): the kinds are not yet settled strings.
        # The others keep the pre-PR-#539 kind="timeout" / 504 for a call that
        # failed to complete, instead of the generic kind-less 500 below.
        _settle_step(None, str(e))
        await _record_job_state(job_id, "error", error_message=str(e))
        if isinstance(e, TerminalInputBlockedError) and e.reason in (
            TerminalInputBlockedReason.IDENTITY_PENDING,
            TerminalInputBlockedReason.AGENT_CHANGED,
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": str(e),
                    "kind": e.reason.value,
                    "terminal_id": None,
                    "retryable": e.reason == TerminalInputBlockedReason.IDENTITY_PENDING,
                },
            )
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail={"message": str(e), "kind": "timeout", "terminal_id": None},
        )
    except (
        KiroV3Refusal,
        KiroCapabilityError,
        KiroAgentPathError,
        KiroAgentIdentityError,
    ) as e:
        # Ordered before the ValueError arm they subclass: a configuration rejection is
        # a bad request, not an unknown terminal.
        _settle_step(None, str(e))
        await _record_job_state(job_id, "error", error_message=str(e))
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except OutputExtractionError as e:
        # Also ordered before the ValueError arm it subclasses. The terminal and
        # the route both resolved and the step ran -- only the response marker
        # was missing -- so this is not a bad terminal reference: 500, not 404
        # (issue #570). The detail is structured like the 502/504 arms, so the
        # worker run_agent_step set on the error is a field the client reads, not
        # an id it scrapes out of the message (issue #1261). The worker is also
        # persisted, as the StepExecutionError arm does, so a caller that reads the
        # job after a transport timeout learns which worker failed.
        raw_worker_id = getattr(e, "terminal_id", None)
        worker_id = raw_worker_id if isinstance(raw_worker_id, str) and raw_worker_id else None
        _settle_step(worker_id, str(e))
        await _record_job_state(job_id, "error", terminal_id=worker_id, error_message=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "message": str(e),
                "kind": "extraction_failed",
                "terminal_id": worker_id,
                # Only when true: a client on another node then doesn't delete the worker.
                **({"terminal_kept": True} if e.terminal_kept is True else {}),
            },
        )
    except TerminalLimitError as e:
        # The node is at its tracked-terminal cap (CAO_MAX_TERMINALS) — surfaced
        # as 429 so a step scheduler can retry on a different node instead of
        # reading a kind-less 500.
        _settle_step(None, str(e))
        await _record_job_state(job_id, "error", error_message=str(e))
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(e))
    except PlanInputsChangedError as e:
        await _record_job_state(job_id, "error", error_message=str(e))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(e), "kind": "plan_inputs_changed"},
        )

    except EphemeralPolicyError as e:
        _settle_step(None, str(e))
        await _record_job_state(job_id, "error", error_message=str(e))
        raise HTTPException(status_code=e.status_code, detail=e.as_detail()) from None
    except DecisionInputError as e:
        _settle_step(None, str(e))
        await _record_job_state(job_id, "error", error_message=str(e))
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except DelegationCeilingError as e:
        # The step's worker would hold tools the caller may not delegate.
        # Nothing ran; 403 with the message naming parent, child and tools.
        _settle_step(None, str(e))
        await _record_job_state(job_id, "error", error_message=str(e))
        raise HTTPException(status_code=e.status_code, detail=str(e)) from None
    except ValueError as e:
        # Unknown terminal / bad input surfaced by the terminal layer.
        await _record_job_state(job_id, "error", error_message=str(e))
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except WorktreeError as e:
        # use_worktree=true against a working_directory that isn't a git repo,
        # or the 'git worktree add' itself failed -- a client-input problem
        # (bad/missing repo), not a server crash.
        _settle_step(None, str(e))
        await _record_job_state(job_id, "error", error_message=str(e))
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        _settle_step(None, str(e))
        await _record_job_state(job_id, "error", error_message=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to run step: {str(e)}",
        )

    finally:
        _bind_unlaunched(launch_plan)


# =============================================================================
# Workflow authoring + structured-return endpoints (issue #312, Bolt 2)
# =============================================================================
# Single integration seam for the `cao workflow` CLI verbs and the
# `workflow_return` MCP tool (B2-BR-10). Core services raise narrow exceptions;
# this boundary maps them to HTTPException (B2-BR-9): ValueError -> 400,
# FileNotFoundError/KeyError -> 404. The run/cancel/status endpoints are Bolt 3.

_WORKFLOW_AUTHORING_PATH_REFUSED_DETAIL = (
    "workflow specification is invalid; correct the request and try again."
)
_WORKFLOW_AUTHORING_STORAGE_DETAIL = {
    "message": "workflow storage failed; retry later or contact the server administrator."
}


def _yaml_write_body(written: Any) -> Dict[str, Any]:
    """The ``POST /workflows`` and ``PUT /workflows/{name}`` body for a YAML write.

    The Python body's four fields (``findings`` is always empty: YAML has no lint
    findings), plus the grammar verdict so the caller sees ``pass_reserved`` and its
    notes without a second validate call. ``written`` is a
    ``workflow_spec_service.YamlSpecWrite``.
    """
    return {
        "name": written.spec.name,
        "path": written.path,
        "content_hash": written.content_hash,
        "findings": [],
        "status": written.validation.status,
        "reserved_notes": list(written.validation.reserved_notes),
    }


@app.post("/workflows/validate")
async def validate_workflow_endpoint(
    body: WorkflowValidateRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Validate a workflow spec without running it (FR-1.3/A1a). Returns ValidationResult.

    Extension-based dispatch (U5, A1a, BR-23a): ``.yaml``/``.yml`` calls
    ``validate_only`` UNCHANGED (FR-5.1); ``.py`` calls ``lint_script``
    DIRECTLY — NOT via ``get_workflow``/``ScriptSpec`` — staying read-only,
    side-effect-free, and collision-check-free like the YAML arm (BR-23b).
    The complete ``ScriptValidationResult`` is returned with ``model_dump()``.

    THE ``source`` FORM (issue #583 Bolt 3, ``authoring-mcp-tools``) validates spec TEXT with no file
    involved, so an agent can validate a draft BEFORE creating it. ``tier`` picks the check:
    ``"python"`` (the default) lints the text and returns ``ScriptValidationResult.model_dump()``;
    ``"yaml"`` runs the text-only ``models.workflow.validate_only`` and returns
    ``ValidationResult.model_dump()``. Both share the UTF-8 check and the byte cap. It writes no temp
    file, deliberately: ``lint_script`` accepts a placeholder path, so materialising the source would add
    a write and a cleanup path to a read-only route for no gain. There is therefore no path to contain
    on this arm — the containment question does not arise rather than being answered.

    STEP PARAMS. For a YAML spec, in either form, once grammar passes, each step's params are
    checked against the params its profile declares (``services.step_params``). Each error is added
    to ``errors`` and makes ``status`` ``fail``. A profile that is missing or fails to load gives no
    errors. The check only loads profiles by name, so no path is built for it here.
    """
    import os as _os

    from cli_agent_orchestrator.services import workflow_spec_service

    if (body.path is None) == (body.source is None):
        # Exactly one, enforced rather than defaulted: silently preferring one form would make a
        # both-supplied request look like it validated the thing the caller meant, which is the
        # ambiguity this check exists to refuse.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "supply exactly one of 'path' or 'source' "
                f"(path={'set' if body.path is not None else 'unset'}, "
                f"source={'set' if body.source is not None else 'unset'})"
            ),
        )

    if body.source is not None:
        from cli_agent_orchestrator.constants import WORKFLOW_MAX_SPEC_BYTES
        from cli_agent_orchestrator.models.workflow import (
            ScriptValidationResult,
            ValidationResult,
        )
        from cli_agent_orchestrator.models.workflow import validate_spec_text as validate_yaml_text
        from cli_agent_orchestrator.services import step_params
        from cli_agent_orchestrator.services.script_lint import lint_script

        try:
            source_size = len(body.source.encode("utf-8"))
        except UnicodeError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="workflow source must be valid UTF-8",
            ) from None
        if body.tier == "yaml":
            if source_size > WORKFLOW_MAX_SPEC_BYTES:
                # The write path's cap and message, so the two cannot disagree about a size.
                return ValidationResult(
                    status="fail",
                    errors=[f"spec exceeds {WORKFLOW_MAX_SPEC_BYTES} bytes (max)"],
                ).model_dump()
            # Text only: the model's validate_spec_text opens no file and never raises.
            result, spec = validate_yaml_text(body.source)
            # Then each step's params against its profile, when grammar passed. Off the
            # loop, since it reads profile files.
            checked = await asyncio.to_thread(step_params.with_step_param_errors, result, spec)
            return checked.model_dump()
        if source_size > WORKFLOW_MAX_SPEC_BYTES:
            # The same cap the write path enforces, checked here too so a caller cannot learn the
            # limit only by trying to create. Message names the limit (unit 2's PERF-3 discipline).
            return ScriptValidationResult(
                status="fail",
                errors=[f"spec exceeds {WORKFLOW_MAX_SPEC_BYTES} bytes (max)"],
            ).model_dump()
        # "<draft>" is a placeholder, never opened. A Python source body has no extension to
        # dispatch on; ``tier`` (default "python") is what says it is a script.
        return lint_script(body.source, "<draft>").model_dump()

    # Bind the narrowed value ONCE rather than re-reading ``body.path`` below. The exactly-one guard
    # above already proved it is not None, but that guard tests ``body.source`` -- so a type checker
    # cannot follow the implication and reported four errors here (``str | None`` reaching
    # ``splitext``, ``validate_info``, ``_safe_spec_path``). Introduced by ``authoring-mcp-tools``
    # when ``path`` became optional at the model level; fixed here because ``mypy`` runs
    # ``continue-on-error`` in CI and would never have failed a PR over it.
    spec_path = body.path
    if spec_path is None:
        # Keep this invariant explicit under ``python -O``. The normal request path is
        # rejected by the exactly-one check above; this defensive arm uses the same
        # path-free client-error convention if the request model is ever mutated.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="supply exactly one of 'path' or 'source'",
        )
    if "tier" in body.model_fields_set:
        # The path form dispatches on the file's extension. A tier here would be a second answer
        # to the same question, so it is refused rather than ignored or preferred.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="tier applies only to the source form",
        )

    ext = _os.path.splitext(spec_path)[1].lower()
    if ext in (".yaml", ".yml"):
        from cli_agent_orchestrator.services import step_params

        try:
            result, spec = workflow_spec_service.validate_spec_file(spec_path)
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        # The same step-params check as the source form, on the spec from that one read.
        checked = await asyncio.to_thread(step_params.with_step_param_errors, result, spec)
        return checked.model_dump()
    if ext == ".py":
        from cli_agent_orchestrator.constants import WORKFLOW_MAX_SPEC_BYTES
        from cli_agent_orchestrator.models.workflow import ScriptValidationResult
        from cli_agent_orchestrator.services.script_lint import lint_script

        try:
            # ``_safe_spec_path`` returns the resolved, contained path; every
            # filesystem op below MUST use THIS value (not ``body.path``) so the
            # resolve-then-contain check dominates the sink (CodeQL sanitizer
            # requirement — it does not track taint through a re-derived path).
            real_path = workflow_spec_service._safe_spec_path(spec_path)
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        try:
            with open(real_path, "rb") as fh:
                # Capped read: an oversized file is rejected without ever
                # being fully read into memory.
                raw = fh.read(WORKFLOW_MAX_SPEC_BYTES + 1)
        except OSError as e:
            return ScriptValidationResult(
                status="fail", errors=[f"could not read spec: {e}"]
            ).model_dump()
        if len(raw) > WORKFLOW_MAX_SPEC_BYTES:
            return ScriptValidationResult(
                status="fail",
                errors=[f"spec exceeds {WORKFLOW_MAX_SPEC_BYTES} bytes (max)"],
            ).model_dump()
        source = raw.decode("utf-8", errors="replace")
        result = lint_script(source, real_path)
        return result.model_dump()
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST, detail=f"unrecognized spec extension: {ext}"
    )


@app.get("/workflows")
async def list_workflows_endpoint(
    dir: Optional[str] = Query(default=None),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> List[Dict]:
    """List indexed workflows, rebuilt from the spec files on disk (FR-2.1)."""
    from cli_agent_orchestrator.services import workflow_spec_service

    try:
        rows = workflow_spec_service.list_workflows(scan_dir=dir)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return [row.model_dump() for row in rows]


# --------------------------------------------------------------------------- #
# ROUTE-ORDERING HAZARD (U4, issue #505, RO-1/RO-2). ``GET /workflows/runs`` MUST
# be declared IMMEDIATELY BEFORE the ``GET /workflows/{name}`` catch-all below.
# FastAPI matches routes in declaration order, and ``{name}`` is a SINGLE path
# segment, so if the catch-all were declared first it would capture the literal
# segment ``runs`` as ``name="runs"`` and this list route would be dead. Do NOT
# "tidy" this route back below the catch-all. Only this bare single-segment
# collection route collides; the deeper two-segment run routes
# (``/workflows/runs/{run_id}`` and ``/workflows/runs/{run_id}/result``) can never
# be shadowed by a single-segment ``{name}`` and are safe at any position. The
# NFR-2a regression test (mirroring the #510 ``/agents/profiles/search`` precedent)
# is the load-bearing guard against a future reorder.
# --------------------------------------------------------------------------- #
@app.get("/workflows/runs")
async def list_workflow_runs_endpoint(
    state: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> List[Dict]:
    """List journaled workflow runs newest-first as narrow summaries (U4, FR-3.3).

    Journal-authoritative read: a thin mapper over U1's
    ``workflow_journal.list_runs`` (RunSummaryRow projection, ORDER BY
    ``started_at DESC, run_id DESC``). The state-legality check that the DAL
    deliberately omits lives at this REST boundary (LR-1): an illegal ``state``
    filter is a 400; a legal-but-unmatched value simply yields ``[]``. ``limit`` is
    clamped to ``[1, 500]`` by FastAPI at the boundary (LR-2). An empty result is a
    200 with ``[]`` (LR-3), never a 404. A ``sqlite3.Error`` from the DAL maps to
    500 (LR-4) — a silently empty list would hide a broken database from a human
    who explicitly asked to list runs.

    No-id ``status`` floor (SR-1, FR-4.8): ``?limit=1`` returns the
    most-recently-started run (any state), which U5/U6 consume to resolve
    ``status`` with no explicit run id.
    """
    import sqlite3
    from dataclasses import asdict

    from cli_agent_orchestrator.models.workflow_runtime import RunState
    from cli_agent_orchestrator.services import workflow_journal

    if state is not None:
        try:
            RunState(state)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"illegal run state filter '{state}'",
            )

    try:
        rows = workflow_journal.list_runs(state=state, limit=limit)
    except sqlite3.Error as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"failed to list runs: {e}",
        )
    return [asdict(row) for row in rows]


@app.get("/workflows/{name}")
async def get_workflow_endpoint(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Return the parsed/validated spec for a workflow name (FR-2.1, A1).

    Widened return: ``get_workflow`` may now resolve a ``.py`` name to a
    ``ScriptSpec`` (U5, C4) — ``.model_dump()`` is unconditional on either
    return type (BR-7a), so no branch is needed here. ``TierCollisionError``
    (a same-stem cross-tier sibling, BR-2/BR-3) maps to 409, checked BEFORE
    the bare ``ValueError`` arm (it is a ``ValueError`` subclass).

    A YAML spec's body also carries ``path``, ``source`` and ``content_hash``
    (the sha256 of the file bytes), so an editor can load the file and send
    ``PUT``'s ``expected_hash``. ``get_workflow_document`` adds them from the
    same single read; the ``WorkflowSpec`` model itself is unchanged because its
    JSON is snapshotted into run journals. A Python body is unchanged.
    """
    from cli_agent_orchestrator.models.workflow import TierCollisionError
    from cli_agent_orchestrator.services import workflow_spec_service

    try:
        document = workflow_spec_service.get_workflow_document(name)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown workflow '{name}'"
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except TierCollisionError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return document


@app.post("/workflows", status_code=status.HTTP_201_CREATED)
async def create_workflow_endpoint(
    body: WorkflowCreateRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Create a NEW workflow spec, Python or YAML, refusing to overwrite one (issue #583 FR-10).

    THE FIRST NETWORK-REACHABLE SPEC WRITE PATH. ``create_workflow`` shipped in Bolt 3 pass 3A and had
    no caller — this endpoint and its ``PUT`` sibling are what make it reachable, for the CLI verbs and
    (from the next batch) the MCP authoring tools, which reach CAO over HTTP like any other client.

    ``SCOPE_WRITE`` rather than ``SCOPE_ADMIN``: writing a spec is a write, not an administrative act.
    ``DELETE``'s admin-only tier reflects that deletion is unrecoverable, whereas create and replacement
    are deliberate write-scoped operations. (Note ``require_any_scope`` is default-off, so the tier is
    inert unless auth is enabled.)

    EVERY GUARANTEE IS THE SERVICE LAYER'S, NOT THIS HANDLER'S. Name and tier validation, the
    existence check, cross-tier collision, the lint gate, path containment, the atomic write and the
    index upsert all live in ``workflow_spec_service``, whose containment guard carries four
    CodeQL-driven constraints that a second implementation here would not reproduce. This handler maps
    exceptions to statuses and nothing else.

    ``tier`` picks the service function: ``"python"`` (the default) is ``create_workflow``, with its
    response unchanged; ``"yaml"`` is ``create_yaml_workflow``, whose response adds the validation
    ``status`` and ``reserved_notes`` (see ``_yaml_write_body``).
    """
    from cli_agent_orchestrator.models.workflow import TierCollisionError
    from cli_agent_orchestrator.services import workflow_spec_service

    try:
        if body.tier == "yaml":
            return _yaml_write_body(
                workflow_spec_service.create_yaml_workflow(body.name, body.source)
            )
        spec = workflow_spec_service.create_workflow(body.name, body.source)
    except FileExistsError as e:
        # 409 rather than 400: the request was well-formed and the caller's next action is to choose
        # another name or switch to PUT, which a validation error would not communicate.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except TierCollisionError as e:
        # A ValueError subclass, so it MUST precede the bare ValueError arm below.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except workflow_spec_service.SpecPathRefusedError:
        logger.error("workflow create refused unsafe spec path", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_WORKFLOW_AUTHORING_PATH_REFUSED_DETAIL,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except OSError:
        logger.error("workflow create storage failed", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_WORKFLOW_AUTHORING_STORAGE_DETAIL,
        )
    return {
        "name": spec.name,
        "path": spec.path,
        "content_hash": spec.content_hash,
        "findings": [finding.model_dump() for finding in spec.findings],
    }


@app.put("/workflows/{name}")
async def update_workflow_endpoint(
    name: str,
    body: WorkflowUpdateRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Update an EXISTING workflow spec, refusing to create one (issue #583 FR-10, FR-8).

    The spec is Python or YAML, as ``tier`` says (below).

    ``PUT`` because this replaces the whole spec at a named location, and the name keys the path exactly
    as it does for ``DELETE``.

    ``expected_hash`` is required by ``update_workflow`` itself and is passed through verbatim. This
    handler NEVER computes or defaults it: doing so would remove FR-8's stale-update check rather than
    weaken it, since a hash read from the file about to be overwritten always matches.
    It is optimistic concurrency control, not an authorization control: write scope authorizes the
    replacement, while the hash prevents an older reader from overwriting newer content.

    ``StaleSpecError`` maps to 409 and its arm MUST precede the bare ``ValueError`` arm, because it is a
    ``ValueError`` subclass and Python matches ``except`` clauses in order. Ordered the other way it
    would transport as 400 — "your request was malformed" — when the true condition is "someone else
    changed this spec", and the caller's next action differs completely. The wrong order produces a
    plausible answer rather than an error, which is why a test asserts the order structurally.

    ``tier`` picks the service function: ``"python"`` (the default) is ``update_workflow``;
    ``"yaml"`` is ``update_yaml_workflow``, which replaces the YAML file at its own path. Both raise
    ``WorkflowWriteConflictError`` when the workflow is in the other tier, and the YAML one also when
    both ``.yaml`` and ``.yml`` are present. It is a ``ValueError`` subclass and maps to 409 ahead of
    the bare ``ValueError`` arm for the same reason.
    """
    from cli_agent_orchestrator.models.workflow import StaleSpecError, TierCollisionError
    from cli_agent_orchestrator.services import workflow_spec_service

    try:
        if body.tier == "yaml":
            return _yaml_write_body(
                workflow_spec_service.update_yaml_workflow(name, body.source, body.expected_hash)
            )
        spec = workflow_spec_service.update_workflow(name, body.source, body.expected_hash)
    except workflow_spec_service.WorkflowNotFoundError:
        # Only the update admission check maps to 404. A later FileNotFoundError
        # means storage changed during the operation and maps through OSError below.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown workflow '{name}'"
        )
    except StaleSpecError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except TierCollisionError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except workflow_spec_service.WorkflowWriteConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except workflow_spec_service.SpecPathRefusedError:
        logger.error("workflow update refused unsafe spec path", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_WORKFLOW_AUTHORING_PATH_REFUSED_DETAIL,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except OSError:
        logger.error("workflow update storage failed", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_WORKFLOW_AUTHORING_STORAGE_DETAIL,
        )
    return {
        "name": spec.name,
        "path": spec.path,
        "content_hash": spec.content_hash,
        "findings": [finding.model_dump() for finding in spec.findings],
    }


@app.delete("/workflows/{name}")
async def delete_workflow_endpoint(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_ADMIN)),
) -> Dict:
    """Delete a workflow's spec file and its index row (FR-2.4)."""
    from cli_agent_orchestrator.services import workflow_spec_service

    try:
        workflow_spec_service.delete_workflow(name)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown workflow '{name}'"
        )
    except workflow_spec_service.SpecPathRefusedError:
        logger.error("workflow delete refused unsafe spec path", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_WORKFLOW_AUTHORING_PATH_REFUSED_DETAIL,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except OSError:
        logger.error("workflow delete storage failed", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_WORKFLOW_AUTHORING_STORAGE_DETAIL,
        )
    return {"success": True, "name": name}


@app.post(
    "/workflows/runs/{run_id}/steps/{step_id}/output",
    response_model=StepOutputResponse,
)
async def record_step_output_endpoint(
    run_id: str,
    step_id: str,
    body: StepOutputRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> StepOutputResponse:
    """Record a worker's structured output for a step (FR-4.1, C5).

    Validation lives at this seam (ADR-4). A schema-invalid output does NOT 500 —
    it is stored with ``validated=False`` / state ``COMPLETED_UNVALIDATED`` and
    returned as a 200 (the engine acts on the flag in Bolt 3). A malformed
    ``run_id`` / ``step_id`` (failing the name regex) maps to 400.
    """
    from cli_agent_orchestrator.services.step_output_store import record_step_output

    try:
        record = record_step_output(
            run_id=run_id,
            step_id=step_id,
            output=body.output,
            output_schema=body.output_schema,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return StepOutputResponse(
        validated=record.validated,
        errors=record.errors,
        state=record.state.value,
    )


# Run-engine endpoints (Bolt 3, N5). ``start_run`` is awaited INLINE (Q1=A): the
# HTTP request is the blocking wait, matching the synchronous ``workflow_run`` MCP
# tool. Error mapping (C5 / B3-BR-14): unknown run/spec -> 404, invalid spec/inputs
# -> 400, cancel-of-finished -> 409, NotBuiltYetError (reserved seam) -> 501,
# WorkflowEngineError -> 500. Narrow exceptions in the service; mapped here.


_EVENTS_ROUTE_PATH = "/workflows/runs/{run_id}/events"


def _events_route_registered() -> bool:
    """Whether THIS build actually serves the events route (CD-1).

    The events route is owned by issue #504 and is absent from this branch, so
    advertising it unconditionally put a link that 404s into EVERY accepted-run
    response. Rather than hard-code either answer — which would need a follow-up
    edit the moment the merge order changed — ask the running app what it serves.
    The check is over the app's own route table (no I/O, no network) and it
    self-heals: the link appears automatically once #504's route is registered,
    with no code change at the rebase.
    """
    return any(getattr(r, "path", None) == _EVENTS_ROUTE_PATH for r in app.routes)


def _run_links(run_id: str) -> Dict[str, str]:
    """Build the 202 body's ``links`` map for a submitted run (U2, ADR-1, RR-2).

    Each value is a **relative** URL (host/port/scheme-agnostic so they work behind
    a proxy and in the test client, which joins them onto its own base URL).
    ``cancel`` resolves to the existing cancel route; ``self``/``status`` both point
    at the snapshot route.

    ``events`` is CONDITIONAL (CD-1): it is present only when this build actually
    serves the route (#504). A ``links`` map is a capability advertisement, and a
    role that 404s is worse than an absent one — a client that feature-detects by
    key presence does the right thing either way, whereas one that trusts an
    advertised role gets a 404 on its first call. Clients must therefore treat
    ``events`` as optional; the four unconditional roles are always present.
    """
    links = {
        "self": f"/workflows/runs/{run_id}",
        "status": f"/workflows/runs/{run_id}",
        "result": f"/workflows/runs/{run_id}/result",
        "cancel": f"/workflows/runs/{run_id}/cancel",
    }
    if _events_route_registered():
        links["events"] = f"/workflows/runs/{run_id}/events"
    return links


# --- Background-drive task registry + admission bound (issue #505 review) ---
#
# STRONG REFERENCES (BG-1). ``asyncio`` keeps only a WEAK reference to a task, so a
# bare ``asyncio.create_task(...)`` whose Task object is discarded can be garbage
# collected while it is suspended on a future it alone roots — the drive simply
# stops, and the journal row it was going to settle stays RUNNING forever. Those
# rows are the durable record this feature exists to provide, so every drive task
# is held in this module-level set until it completes and discards itself via a
# done-callback.
_background_drives: "set[asyncio.Task]" = set()

# ADMISSION BOUND (AB-1). See WORKFLOW_MAX_CONCURRENT_BACKGROUND_DRIVES: the async
# route has none of the blocking route's natural back-pressure, so the semaphore is
# the only thing standing between N submits and N concurrent drives. Created lazily
# because a module-level asyncio primitive binds to whatever loop is current at
# import time, which is not necessarily the loop the app runs on (notably under
# TestClient, which creates a fresh loop per client).
_drive_semaphore: "Optional[asyncio.Semaphore]" = None
_QUEUED_CLAIM_WAIT_SECONDS = 30.0


def _get_drive_semaphore() -> asyncio.Semaphore:
    """Return the process-wide background-drive admission semaphore (AB-1, lazy)."""
    from cli_agent_orchestrator.constants import WORKFLOW_MAX_CONCURRENT_BACKGROUND_DRIVES

    global _drive_semaphore
    if _drive_semaphore is None:
        _drive_semaphore = asyncio.Semaphore(WORKFLOW_MAX_CONCURRENT_BACKGROUND_DRIVES)
    return _drive_semaphore


def _schedule_background_drive(
    record: Any,
    spec: Any,
    run_id: str,
    tier: str,
    inputs: Dict[str, Any],
    *,
    working_directory: Optional[str] = None,
) -> "asyncio.Task":
    """Schedule a background drive, holding a STRONG reference to its Task (BG-1).

    The done-callback discards the reference on EVERY completion path (normal,
    exception, cancellation), so the set cannot grow without bound. Returns the
    Task so a caller/test can await or cancel it.
    """
    task = asyncio.create_task(
        _run_in_background(
            record,
            spec,
            run_id,
            tier,
            inputs,
            working_directory=working_directory,
        ),
        name=f"workflow-drive-{run_id}",
    )
    _background_drives.add(task)
    task.add_done_callback(_background_drives.discard)
    return task


async def _run_in_background(
    record: Any,
    spec: Any,
    run_id: str,
    tier: str,
    inputs: Dict[str, Any],
    *,
    working_directory: Optional[str] = None,
) -> None:
    """The fire-and-forget background drive for an async-submitted run (U2, C2).

    Scheduled with ``asyncio.create_task`` AFTER the durable insert committed and
    the 202 was returned — it holds no client socket. It invokes ONLY the dedicated
    **prepared** engine entries (``start_run_prepared`` /
    ``run_script_workflow_prepared``), never the blocking ``start_run`` /
    ``run_script_workflow`` (which would re-admit and re-insert — the double-insert
    / double-admission hazard, ADR-3 / DR-1). The prepared entries' own
    write-through settles the terminal state.

    BR-1: it NEVER re-raises into the event loop — every exception is terminal for
    the task. BR-2: if an exception escaped BEFORE the engine settled the row, it
    best-effort marks the run FAILED (its own ``try``/``except``) so a scheduling
    bug can never orphan a run stuck in RUNNING. The ``ScriptRunRecord`` carries no
    ``inputs`` field, so the resolved inputs are threaded in explicitly to build the
    script spawn env via the single-homed public ``build_env`` seam.

    BR-2a (issue #505 review): the backstop covers CANCELLATION too. ``CancelledError``
    derives from ``BaseException``, NOT ``Exception``, so an ``except Exception``
    backstop does not see it — on interpreter shutdown (or any task cancel) the
    exception would propagate straight out and leave the journal row stuck in
    RUNNING forever, exactly the outcome BR-2 exists to prevent. It is handled in its
    OWN arm that writes the same FAILED backstop and then RE-RAISES, because
    swallowing a cancellation would break cooperative-cancellation semantics for the
    caller. The semaphore (AB-1) is acquired here rather than in the handler so a
    queued run still holds its durable row and its already-returned 202.

    BR-2b (PR #525 review): the backstop is STATE-GUARDED. Written unconditionally it
    fired on any exception, including one raised AFTER the engine had already settled
    the row — turning a true COMPLETED/CANCELLED into a false FAILED. The journal row
    is the durable record of what actually happened, so a wrong terminal state is
    worse than the orphaned-RUNNING hole BR-2 closes: an orphan is visibly stuck,
    whereas a wrong terminal state is indistinguishable from a real one. The guard is
    a conditional UPDATE in the DAL (``settle_run_state_if_running``), atomic rather
    than a read-then-write here, so no concurrent settle can land between the check
    and the write. The never-settled case still lands FAILED — BR-2's guarantee is
    narrowed, not removed.
    """
    from cli_agent_orchestrator.models.workflow_runtime import RunState
    from cli_agent_orchestrator.services import script_runner, workflow_journal, workflow_service

    def _failed_backstop(why: str) -> None:
        """Mark the run FAILED **only if still RUNNING**; itself guarded so it can never re-raise."""
        try:
            settled = workflow_journal.settle_run_state_if_running(
                run_id, RunState.FAILED.value, workflow_service._now()
            )
            active_record = workflow_service.run_registry.get(run_id)
            if settled and active_record is record and active_record is not None:
                active_record.state = RunState.FAILED
                active_record.finished_at = workflow_service._now()
            if not settled:
                # BR-2b: the engine already settled this row. Logged explicitly —
                # an unobservable no-op is indistinguishable from a broken guard
                # when this is read back after an incident.
                logger.info(
                    "background workflow run '%s' already settled; FAILED backstop "
                    "not written (%s)",
                    run_id,
                    why,
                )
        except Exception:  # noqa: BLE001 — the backstop is itself best-effort
            logger.error(
                "background workflow run '%s' FAILED-backstop journal write failed (%s)",
                run_id,
                why,
                exc_info=True,
            )

    queued_generation = record.generation if tier == "script" else None
    try:
        async with _get_drive_semaphore():
            if tier == "yaml":
                await workflow_service.start_run_prepared(record)
            else:
                script_record = cast(script_runner.ScriptRunRecord, record)
                claim_deadline = asyncio.get_running_loop().time() + _QUEUED_CLAIM_WAIT_SECONDS
                # No await may intervene from the claim loop's final check to the prepared drive's add.
                while (
                    run_id in workflow_service._active_drives
                    and workflow_service.run_registry.get(run_id) is record
                    and script_record.generation == queued_generation
                    and script_record.state == RunState.RUNNING
                    and not script_record.cancelled
                ):
                    if asyncio.get_running_loop().time() >= claim_deadline:
                        logger.warning(
                            "background workflow run '%s' resume claim wait timed out; "
                            "releasing background capacity without settling the run",
                            run_id,
                        )
                        return
                    await asyncio.sleep(0.05)
                try:
                    row = workflow_journal.get_run(run_id)
                except Exception:  # noqa: BLE001 — a transient read must not lose an admitted run
                    logger.warning(
                        "background workflow run '%s' journal recheck failed", run_id, exc_info=True
                    )
                    row = None
                    journal_unavailable = True
                else:
                    journal_unavailable = False
                # A queued cancel or resume can supersede this attempt before capacity frees (#745).
                if record.cancelled:
                    reason = "cancelled"
                elif record.state != RunState.RUNNING:
                    reason = "record no longer running"
                elif record.generation != queued_generation:
                    reason = "generation superseded"
                elif workflow_service.run_registry.get(run_id) is not record:
                    reason = "record superseded"
                elif run_id in workflow_service._active_drives:
                    reason = "resume already driving"
                elif not journal_unavailable and (
                    row is None or row.state != RunState.RUNNING.value
                ):
                    reason = "journal row no longer running"
                elif (
                    not journal_unavailable
                    and row is not None
                    and row.generation != queued_generation
                ):
                    reason = "journal generation superseded"
                else:
                    reason = None
                if reason is not None:
                    logger.info(
                        "background workflow run '%s' skipped queued spawn: %s", run_id, reason
                    )
                    return
                env = script_runner.build_env(run_id, "1", inputs)
                await script_runner.run_script_workflow_prepared(
                    cast(script_runner.ScriptRunRecord, record),
                    source=spec.source,
                    env=env,
                    working_directory=working_directory,
                )
    except asyncio.CancelledError:
        # BR-2a: cancellation is NOT an Exception subclass — settle the durable row
        # before letting the cancellation continue to propagate.
        logger.warning("background workflow run '%s' drive cancelled; marking FAILED", run_id)
        _failed_backstop("cancelled")
        raise
    except Exception:  # noqa: BLE001 — BR-1: the task must never re-raise into the loop
        logger.error("background workflow run '%s' drive failed", run_id, exc_info=True)
        # BR-2: the engine's own write-through normally settles the terminal state;
        # this only fires if the exception escaped before the engine settled the row.
        _failed_backstop("drive raised")
    finally:
        if tier == "script":
            from cli_agent_orchestrator.services import frozen_run_memory

            frozen_run_memory.clear_admission(run_id)


class PlanApprovalRequest(BaseModel):
    """Body of the approve-a-plan request (issue #583 Bolt 2, unit ``approval-operation``).

    ``plan_id`` IS A BODY FIELD AND NEVER A PATH SEGMENT, on purpose. It contains a ``:``
    (``plan-v1:…``) and ``approval_store`` requires it be stored and compared VERBATIM, never parsed
    and never normalised — a normalisation is how two distinct plans could come to share one
    approval. A path segment invites percent-encoding, decoding and normalisation from every layer
    between the client and this handler; a body field makes verbatimness a property of the transport
    instead of a hope.

    THERE IS NO ``approved_by`` FIELD, also on purpose. Accepting one would create free text that
    nothing can verify and that any caller could set to any value — the appearance of accountability
    with none of the substance. It is resolved server-side instead, which at least makes it a true
    statement about which local account performed the call.
    """

    plan_id: str


@app.post("/workflows/plans/approve")
async def approve_workflow_plan_endpoint(
    body: PlanApprovalRequest,
    # SCOPE_ADMIN ONLY, AND DELIBERATELY NARROWER THAN EVERY SIBLING WORKFLOW ENDPOINT, which accept
    # ``SCOPE_WRITE, SCOPE_ADMIN``. DO NOT "align" this with them — widening it silently defeats the
    # control. Approving a plan is an AUTHORISATION act rather than ordinary data mutation, and the
    # MCP surface deliberately ships no grant tool so an agent cannot approve the plan it just wrote
    # (issue #583 Bolt 2 ``approval-operation`` Q1). But the MCP boundary reaches the backplane over
    # HTTP — that is exactly what ``test_http_only_boundary.py`` enforces — so if this endpoint
    # accepted ``cao:write`` and an agent's token were write-scoped, the agent could grant by calling
    # here directly and the missing tool would be a speed bump rather than a control.
    #
    # Honest caveat, recorded rather than implied away: ``require_any_scope`` is default-off, so in a
    # default install this changes nothing. ``SCOPE_WRITE, SCOPE_ADMIN`` is equally inert there; the
    # two differ ONLY when auth is enabled, which is the one case the distinction was asked for.
    _scopes: List[str] = Depends(require_any_scope(SCOPE_ADMIN)),
) -> Dict:
    """Approve a plan identifier so its runs may start (issue #583 FR-8).

    Idempotent: approving an already-approved plan changes nothing and SAYS SO, reporting the
    ORIGINAL ``approved_at``/``approved_by``. ``approval_store.grant`` is ``INSERT OR IGNORE``
    because an update path could transfer an existing approval to a changed plan, so a plain
    "success" here would leave an operator unable to tell "I have just approved this" from "this was
    approved last week by someone else and my grant did nothing".

    Success is derived from a READ-BACK rather than from the absence of an exception, because
    ``INSERT OR IGNORE`` succeeds silently whether or not it inserted. A missing row afterwards is
    an error, never a cheerful success — this unit's worst failure mode is a command that appears to
    work, leaving the operator to meet the same refusal on the next run with no explanation.
    """
    plan_id = body.plan_id
    if not plan_id or not plan_id.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="plan_id is required")

    existing = await asyncio.to_thread(approval_store.get_approval, plan_id)
    if existing is not None:
        logger.info(
            "workflow plan approval: %s was already approved at %s by %s (no change)",
            plan_id,
            existing.approved_at,
            existing.approved_by,
        )
        return {
            "plan_id": plan_id,
            "approved": True,
            "changed": False,
            "approved_at": existing.approved_at,
            "approved_by": existing.approved_by,
        }

    approved_by = approval_provenance.local_account()
    try:
        await asyncio.to_thread(approval_store.grant, plan_id, approved_by)
        recorded = await asyncio.to_thread(approval_store.get_approval, plan_id)
    except Exception as e:  # noqa: BLE001 — surfaced, never swallowed into a false success
        logger.error("workflow plan approval: grant for %s failed: %s", plan_id, e)
        raise HTTPException(status_code=500, detail=f"could not record approval: {e}")

    if recorded is None:
        # A database fault that ``approval_store`` converted to a quiet None. Correct for the GATE,
        # which must fail closed; wrong to read here as "not approved yet, all fine".
        logger.error("workflow plan approval: grant for %s did not persist", plan_id)
        raise HTTPException(status_code=500, detail="approval did not persist")

    logger.info("workflow plan approval: %s approved by %s", plan_id, recorded.approved_by)
    return {
        # Echoed VERBATIM. Returning a normalised form would teach a caller that some other
        # spelling is equivalent, which is exactly the equivalence approval_store forbids.
        "plan_id": plan_id,
        "approved": True,
        "changed": True,
        "approved_at": recorded.approved_at,
        "approved_by": recorded.approved_by,
    }


@app.get("/workflows/runs/{run_id}/plan")
async def get_workflow_run_plan_endpoint(
    run_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Report a run's plan identifier and whether it is approved (issue #583 FR-8).

    READ-ONLY, and a NEW route rather than an extension of ``GET /workflows/runs/{run_id}``: adding
    fields to a shipped response would change a surface every existing caller already parses, which
    C-1 forbids.

    This is what the read-only MCP tool consults, so an agent that meets an approval refusal can tell
    the operator WHICH ``plan_id`` to approve. It cannot grant one — that is the CLI's, behind
    ``cao:admin``.

    ``plan_id`` is ``None`` for a YAML run (which never freezes a manifest) and for a script run whose
    freeze failed. Both are reported as ``None`` rather than as "unapproved", because "this run has no
    plan identifier" and "this plan is not approved" call for entirely different operator actions.
    """
    # Imported locally, matching the other run-row handlers in this module (see the resume endpoint).
    from cli_agent_orchestrator.services import workflow_journal

    row = await asyncio.to_thread(workflow_journal.get_run, run_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown run '{run_id}'")

    # Reuses the gate's extractor rather than parsing the manifest a second way: two extractors
    # disagreeing about what a run's plan_id is would be worse than either being wrong alone.
    plan_id = approval_gate.plan_id_from_manifest(row.manifest_json)
    if plan_id is None:
        return {"run_id": run_id, "tier": row.tier, "plan_id": None, "approved": None}

    approval = await asyncio.to_thread(approval_store.get_approval, plan_id)
    return {
        "run_id": run_id,
        "tier": row.tier,
        "plan_id": plan_id,
        "approved": approval is not None,
        "approved_at": approval.approved_at if approval else None,
        "approved_by": approval.approved_by if approval else None,
    }


# --- The approval-refusal detail (issue #583 Bolt 3, ``authoring-sequence``) -----------------
#
# FR-10 states the authoring sequence as "describe -> author -> validate -> PRESENT PLAN -> APPROVE
# -> run -> observe", and that centre link was not executable before this. Three facts composed into
# a dead end:
#
#   1. A refused start writes NO run row -- ``approval_gate.ensure_plan_approved_recorded`` runs in
#      ``script_runner`` before ``workflow_journal.insert_run`` is called, deliberately, because
#      "every first run of every new plan is refused by design, so recording them would durably
#      record runs that never happened".
#      (Since issue #1669 the refusal itself is remembered in ``workflow_plan_request``, one row
#      per plan, so ``GET /needs-you`` can list it. That is not a run row and not an approval.)
#   2. So ``workflow_plan_approval(run_id)`` -- the only surface that reports a ``plan_id`` as a
#      FIELD -- has nothing to read on the first run of a new plan. It works from the SECOND run
#      onward, i.e. never when the sequence needs it.
#   3. These handlers transported ``detail=str(e)``, discarding the ``plan_id`` the exception carries
#      expressly so it can travel ("the operator's ONLY handle on what to approve").
#
# What was left was scraping ``Plan 'plan-v1:<hex>' has not been approved`` out of prose, which
# ``services.md`` forbids in terms: a caller that can read the body branches on the field.
#
# ONE BUILDER FOR ALL SIX RAISE SITES, and the reasoning is ``ensure_plan_approved``'s own for being
# one function rather than three inline checks: three copies of an authorisation-related decision is
# three chances for one to drift, and both start arms must agree or a run's approvability would
# depend on which route started it.
#
# It lives HERE rather than in ``approval_gate``: ``kind`` names a wire contract and the status
# mapping belongs to the route, so putting it in the service would give a transport concern to a
# module that has no other transport knowledge.
#
# NOT A PYDANTIC MODEL. ``HTTPException(detail=...)`` accepts any JSON-serialisable value and does not
# validate it, so a model would be constructed and immediately dumped -- no enforcement where it
# matters. It would also put a response shape in ``models/workflow.py``, whose ``LintFinding`` has
# already shown the cost of that placement (a closed ``Literal`` there raises ``ValidationError``
# from call sites that never imported it). The shape is enforced by an exact-key-set test instead,
# which is the layer where it can actually fail. The local precedent is the 422 on this same route:
# ``detail={"findings": ...}`` is already a plain dict.
_REFUSAL_KIND_APPROVAL_REQUIRED = "approval_required"
_REFUSAL_KIND_PLAN_IDENTITY_UNAVAILABLE = "plan_identity_unavailable"


def _approval_refusal_detail(error: approval_gate.PlanApprovalRequiredError) -> Dict[str, Any]:
    """Build the structured ``detail`` for an approval refusal (403) or a failed freeze (503).

    ``kind`` IS AUTHORITATIVE and the HTTP status mirrors it -- the contract the run-step route
    already documents, reused rather than reinvented. A caller that can read the body must branch on
    the field.

    EXACTLY THREE KEYS. Not the manifest, not the source hash, not the resolved inputs, not the spec
    path. A refusal must not become an oracle for anything but the plan's identity: inputs are
    journaled in plaintext and may name paths, and the spec path would disclose filesystem layout to
    a caller that only asked to run something. An agent presenting a plan for review would LIKE those
    fields -- that is a plan-preview surface's job, where the disclosure is the caller's explicit
    request rather than a side effect of being refused.

    ``plan_id`` is PRESENT-AND-NULL on the 503, never absent, so one reader handles both statuses
    without an isinstance or status check first. It is ``None`` there by definition of the condition:
    the identifier that is the operator's only handle is exactly what could not be read.

    NO NORMALISATION, ever. ``cao workflow approve`` records the constraint in the inbound direction
    -- "a normalisation is how two distinct plans could share one approval" -- and outbound the
    caller's next act is to pass this value to ``approve``, so a transformation here produces either a
    rejected approval or one that matches the wrong plan.

    Reads ONLY the exception. It must not re-derive the identifier from the manifest: a second
    extraction could disagree with the gate's, which is exactly what ``plan_id_from_manifest``'s
    docstring exists to prevent, and it would add a read to a refusal path.

    ``message`` is ``str(error)`` verbatim -- no rewording, and nothing from the request interpolated
    into it. This body is rendered into a terminal and into an agent's context, so a caller-controlled
    substring here would be an injection surface into whatever reads it.
    """
    kind = (
        _REFUSAL_KIND_PLAN_IDENTITY_UNAVAILABLE
        if isinstance(error, approval_gate.PlanIdentityUnavailableError)
        else _REFUSAL_KIND_APPROVAL_REQUIRED
    )
    return {"kind": kind, "plan_id": error.plan_id, "message": str(error)}


def _script_root(value: Optional[str]) -> str:
    """Resolve one canonical script-run root without disclosing refused paths."""
    root = os.path.realpath(value if value is not None else os.getcwd())
    # Containment guard BEFORE the first filesystem touch (CodeQL py/path-injection):
    # realpath() of a request value is still a request value, and ``isdir`` is the
    # first thing that reads the disk with it. After realpath() the guard is always
    # true, so it changes no answer; it is the same check resolve_and_validate_path
    # makes, here placed ahead of the existence probe.
    if not root.startswith("/"):
        raise HTTPException(
            status_code=422,
            detail="working_directory must name an existing directory",
        )
    if not os.path.isdir(root):
        raise HTTPException(
            status_code=422,
            detail="working_directory must name an existing directory",
        )
    try:
        return resolve_and_validate_path(root, description="working_directory")
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail="working_directory must not be a blocked system directory",
        ) from None


@app.post("/workflows/runs")
async def start_workflow_run_endpoint(
    body: WorkflowRunRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Resolve a spec, run it to completion inline, return the WorkflowRunResult.

    Tier dispatch (U5, A3, BR-8): ONE ``isinstance(spec, ScriptSpec)`` check,
    immediately after ``get_workflow`` resolves the spec — no downstream code
    re-derives the tier. The YAML arm (``start_run``) is called UNCHANGED
    (FR-5.1). The script arm pre-checks run_id availability itself (BR-9a —
    ``run_script_workflow`` has no admission gate of its own) before calling
    ``run_script_workflow``; a lint failure maps to 422 with a findings body
    (BR-10), via the shared ``render_findings`` helper. A YAML step whose params
    do not fit its profile's declaration is a 422 with the messages in ``detail``,
    raised by ``start_run`` before any journal row.
    """
    import uuid

    from cli_agent_orchestrator.models.workflow import (
        NotBuiltYetError,
        ScriptSpec,
        StepParamError,
        TierCollisionError,
        UpgradeRequired,
    )
    from cli_agent_orchestrator.services import (
        script_runner,
        workflow_service,
        workflow_spec_service,
    )

    try:
        spec = workflow_spec_service.get_workflow(body.name_or_path)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"unknown workflow '{body.name_or_path}'",
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except TierCollisionError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except UpgradeRequired as e:
        # The file is valid in an older YAML format: it runs once it is upgraded.
        # A ValueError subclass, so this arm precedes the bare one.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    run_id = body.run_id or f"run-{uuid.uuid4().hex[:16]}"

    if isinstance(spec, ScriptSpec):
        root = _script_root(body.working_directory)
        # Unit A (ADR-6 / blocker #2): validate + cap the inputs BEFORE any
        # journal row or registry entry is created — no orphan RUNNING row can
        # result from bad/oversized input (BR-A3). The RESOLVED map (defaults
        # filled, types checked, undeclared rejected) is what gets journaled and
        # delivered, never the raw request body.
        from cli_agent_orchestrator.constants import WORKFLOW_INPUTS_MAX_BYTES

        try:
            resolved = workflow_service._validate_inputs(spec, body.inputs)
            payload = json.dumps(resolved, separators=(",", ":"))
            if len(payload.encode("utf-8")) > WORKFLOW_INPUTS_MAX_BYTES:
                raise ValueError(f"workflow inputs exceed {WORKFLOW_INPUTS_MAX_BYTES} bytes")
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        try:
            workflow_service._check_run_id_available(run_id)
        except KeyError as e:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
        try:
            result = await script_runner.run_script_workflow(
                spec,
                resolved,
                run_id,
                working_directory=root,
                **_workflow_caller_kwargs(body.caller_id),
            )
        except script_runner.ScriptLintError as e:
            raise HTTPException(
                status_code=422,
                detail={"findings": workflow_spec_service.render_findings(e.findings)},
            )
        except approval_gate.PlanIdentityUnavailableError as e:
            # MUST precede the PlanApprovalRequiredError arm below: it is a subclass, and Python
            # matches except clauses in order, so the broad-first ordering would silently return 403
            # for a failed freeze -- a wrong answer that reads as a correct one.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_approval_refusal_detail(e),
            )
        except approval_gate.PlanApprovalUnavailableError as e:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
        except approval_gate.PlanApprovalRequiredError as e:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=_approval_refusal_detail(e)
            )
        except KeyError as e:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        return result.model_dump()

    try:
        # ``caller_id`` is forwarded only when supplied, so an operator-started
        # run is byte-identical to the pre-ceiling call.
        result = await workflow_service.start_run(
            spec, body.inputs, run_id, **_workflow_caller_kwargs(body.caller_id)
        )
    except NotBuiltYetError as e:
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(e))
    except StepParamError as e:
        # Before the ValueError arm: StepParamError is a ValueError subclass.
        raise HTTPException(status_code=422, detail=str(e))
    except KeyError as e:
        # Duplicate run_id is a conflict, not a 404.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except workflow_service.WorkflowEngineError as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))
    return result.model_dump()


@app.post("/workflows/runs:submit", status_code=status.HTTP_202_ACCEPTED)
async def submit_workflow_run_endpoint(
    body: WorkflowRunRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Submit a workflow run asynchronously: durably record it, ack 202, drive in background.

    THE SPINE (U2, FR-2.1..FR-2.6). Unlike the blocking ``POST /workflows/runs``
    (untouched, byte-compatible), this route acks with **202** the instant the run
    is durably journaled, then drives the run in a fire-and-forget background task.
    It upholds two invariants on the write side: ``run-id-allocated-before-ack``
    (INV-1 — the durable insert is awaited and complete before the 202) and
    no-orphan-RUNNING-row (validate/lint/reserved-mode/insert are ordered so no 202
    or RUNNING row exists for a rejected run).

    The steps run STRICTLY in order — reordering breaks one of the two invariants:

    0. Key-shape validation THEN the admission gate, both for a caller-supplied id
       and both BEFORE spec resolve (OR-4). A malformed ``body.run_id`` returns 400
       and a colliding one returns 409, in each case even when ``name_or_path``
       names a nonexistent spec — so neither is masked by a 404. Validating the key
       shape HERE (not only inside the engine entry) is load-bearing: the prepared
       background entries are reached only AFTER the durable insert and the 202, so
       an engine-side ``_validate_key_part`` failure would surface as a background
       task error on an already-acked run instead of the blocking twin's 400.
    1. Resolve the spec (same error mapping as the blocking route).
    2. Mint or accept the run id (identical to the blocking route).
    3. Validate + cap inputs BEFORE any create (OR-1, NFR-4) — no row yet.
    4. Script tier: lint gate -> 422 (OR-2); reserved YAML mode or step call -> 501 (OR-3) —
       both BEFORE any insert, so a rejected run leaves NO durable row and NO 202. A YAML
       step whose params do not fit its profile's declaration -> 422, also before it.
    5. The awaited HARD atomic durable insert (INV-1, TR-1) — a ``sqlite3.Error``
       aborts with 500 and NO 202. This is the one deliberate deviation from the
       engines' best-effort write. An ``IntegrityError`` is special-cased FIRST
       (it is an ``Error`` subclass, so arm order is load-bearing) and maps to
       409: it means a concurrent submit won the race for this run id, which is
       the same collision step 0 reports as 409 when it can see it serially.
    6. Register the tier-appropriate in-process record (the SAME record C2 drives).
    7. Schedule the background drive through ``_schedule_background_drive`` — the
       registry helper, NOT a bare ``asyncio.create_task`` (see BG-1 at step 7).
    8. Return 202 ``{run_id, state:"running", links}``.
    """
    import sqlite3
    import uuid

    from cli_agent_orchestrator.constants import WORKFLOW_INPUTS_MAX_BYTES
    from cli_agent_orchestrator.models.workflow import (
        NotBuiltYetError,
        ScriptSpec,
        StepParamError,
        TierCollisionError,
        UpgradeRequired,
    )
    from cli_agent_orchestrator.models.workflow_runtime import RunState, StepState
    from cli_agent_orchestrator.services import (
        launch_guard,
        script_runner,
        step_params,
        workflow_journal,
        workflow_service,
        workflow_spec_service,
    )

    # --- Step 0: admission gate FIRST for a caller-supplied id (OR-4) ---
    # BEFORE spec resolve, so a colliding id + nonexistent spec returns 409, not
    # 404. A minted id has no step-0 gate (collision probability negligible; the
    # atomic insert's IntegrityError is the backstop).
    #
    # TWO checks, in the SAME order the blocking twin runs them (workflow_service
    # .start_run L795-796): FORMAT first (_validate_key_part -> 400), then
    # UNIQUENESS (_check_run_id_available -> 409). Both are required here because
    # the async path's prepared engine entry (``start_run_prepared``) is the
    # drive-only tail of ``start_run`` — it deliberately re-runs NO admission, so
    # it never validates the key. Without this line the twins split their contract:
    # the same malformed id yields 400 on POST /workflows/runs and 202 here, and a
    # durable journal row commits for a run that can never execute while the caller
    # holds a run_id and a ``links`` block that will never resolve. (Nothing escapes
    # onto disk either way — ``step_output_store`` re-validates both key parts at
    # its own boundary, L129-130 — so this is a contract defect, not traversal.)
    if body.run_id:
        try:
            workflow_service._validate_key_part(body.run_id, "run_id")
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        try:
            workflow_service._check_run_id_available(body.run_id)
        except KeyError as e:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))

    # --- Step 1: resolve the spec (mapping identical to the blocking route) ---
    try:
        spec = workflow_spec_service.get_workflow(body.name_or_path)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"unknown workflow '{body.name_or_path}'",
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except TierCollisionError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except UpgradeRequired as e:
        # The file is valid in an older YAML format: it runs once it is upgraded.
        # A ValueError subclass, so this arm precedes the bare one.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    # --- Step 2: mint or accept the run id (identical to the blocking route) ---
    run_id = body.run_id or f"run-{uuid.uuid4().hex[:16]}"

    # --- Step 3: validate + cap inputs BEFORE any create (OR-1, NFR-4). No row
    # yet — a validation failure never leaves an orphan RUNNING row. ---
    try:
        resolved = workflow_service._validate_inputs(spec, body.inputs)
        payload = json.dumps(resolved, separators=(",", ":"))
        if len(payload.encode("utf-8")) > WORKFLOW_INPUTS_MAX_BYTES:
            raise ValueError(f"workflow inputs exceed {WORKFLOW_INPUTS_MAX_BYTES} bytes")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    started_at = workflow_service._now()
    record: Any
    tier: str

    # Steps 4-6 branch by tier via ONE ``isinstance`` check (mirrors the blocking
    # route's tier split). Each arm: (4) its pre-insert gate, which raises BEFORE
    # any insert so a rejected run leaves NO durable row and NO 202; (5) the awaited
    # HARD durable insert; (6) the in-process record C2 will drive.
    if isinstance(spec, ScriptSpec):
        root = _script_root(body.working_directory)
        # Step 4 — script lint gate (OR-2): a lint fail -> 422 with a findings body,
        # in the handler's validation phase (never deferred into the background
        # task, where a 202 + RUNNING row would already exist).
        lint_result = script_runner.lint_script(spec.source, spec.path)
        if lint_result.status == "fail":
            raise HTTPException(
                status_code=422,
                detail={"findings": workflow_spec_service.render_findings(lint_result.findings)},
            )
        # Step 4b — approval gate (issue #583 Bolt 2, ``approval-gate``). Built ONCE here and handed
        # to the INSERT below unchanged, so the manifest that is CHECKED is byte-identical to the one
        # STORED. Gating BEFORE the INSERT means a refused start leaves no ``workflow_run`` row: every
        # first run of a new plan is refused by design, so recording them would durably record runs
        # that never happened. The blocking arm in ``script_runner`` gates identically at its Step 0b,
        # because otherwise a run's approvability would depend on which route started it. No-ops
        # entirely when enforcement is disabled through the explicit settings-file opt-out.
        frozen = await asyncio.to_thread(
            manifest_freeze.freeze_manifest,
            source_hash=spec.content_hash,
            inputs=resolved,
            cwd=root,
        )
        from cli_agent_orchestrator.services import frozen_run_memory

        admitted_memory = await asyncio.to_thread(frozen_run_memory.resolve_at_admission, root)
        memory_digest = frozen_run_memory.digest(admitted_memory)
        manifest_json = frozen.manifest_json
        try:
            # Keep the admission snapshot even if the profile set changes during
            # the gate: the guard is built from the SAME profile-set read the plan_id
            # was computed from (PR #1000, P3-3). Preserve the gate's refusal
            # precedence on capture failure.
            capture_error = None
            try:
                # Called inside the lambda, not passed to to_thread as a value, so the
                # call-site lint (test_callsite_lint_rules rule 4) can see the keyword.
                guard = await asyncio.to_thread(
                    lambda: launch_guard.capture(
                        profile_set=frozen.profile_set,
                        root_identity=frozen.root_identity,
                    )
                )
            except approval_gate.PlanIdentityUnavailableError as exc:
                capture_error = exc
            await approval_gate.ensure_plan_approved_recorded(
                tier="script",
                manifest_json=manifest_json,
                unavailable_reason=frozen.unavailable_reason or "internal",
                workflow_name=spec.name,
            )
            if capture_error is not None:
                raise capture_error
        except approval_gate.PlanIdentityUnavailableError as e:
            # 503, not 403: the freeze above returned None, so CAO could not complete its own work and
            # nothing about the caller was wrong. MUST precede the arm below, which is its base class
            # -- a broad-first ordering returns 403 and reads as correct.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_approval_refusal_detail(e),
            )
        except approval_gate.PlanApprovalUnavailableError as e:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
        except approval_gate.PlanApprovalRequiredError as e:
            # 403, distinct from this endpoint's 409 (run_id collision) and 422 (lint / corrupt), so a
            # caller can tell "needs approval" from "the run broke".
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=_approval_refusal_detail(e)
            )
        spec_snapshot = script_runner.build_script_snapshot(
            spec,
            working_directory=root,
            launch_guard=guard,
        )
        # Step 5 — the script row is a single INSERT (no seed steps), already
        # atomic on its own connection. This is the one deliberate deviation from
        # the engines' best-effort write: awaited, and its failure aborts with 500.
        try:
            await asyncio.to_thread(
                workflow_journal.insert_run,
                run_id,
                spec.name,
                spec_snapshot,
                payload,
                RunState.RUNNING.value,
                started_at,
                "script",
                "1",
                # issue #583 Bolt 2, ``manifest-freeze``: the frozen manifest rides the SAME
                # INSERT as the run row (ADR-583-4's no-two-writes lesson). This is the ASYNC
                # script arm; the blocking arm freezes in ``script_runner`` the same way, and
                # BOTH script entry points must freeze or a run's approvability would depend on
                # which route started it. ``build_manifest_json`` is total and returns None on
                # failure, which writes NULL and fails CLOSED at the approval gate.
                # ``approval-gate`` (Bolt 2 unit 7) built this value at Step 4b and has already gated
                # on it; reusing it rather than rebuilding is what makes checked-equals-stored true.
                manifest_json,
                **_workflow_caller_kwargs(body.caller_id),
                memory_digest=memory_digest,
            )
        except sqlite3.IntegrityError:
            # TOCTOU (PR #525 review): step 0's uniqueness check and this insert are
            # not one atomic operation, so two concurrent submits carrying the SAME
            # caller-supplied run_id can both pass step 0. The loser's PRIMARY KEY
            # violation is the same collision step 0 reports as 409 when it sees it
            # serially, so it must answer 409 too — a 500 would tell the caller the
            # server broke when in fact their run id was simply taken. Ordered BEFORE
            # the generic arm: IntegrityError is a sqlite3.Error subclass.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"run id '{run_id}' already exists",
            )
        except sqlite3.Error as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"failed to durably record run '{run_id}': {e}",
            )
        # Step 6 — the live script record.
        frozen_run_memory.hold_admission(run_id, admitted_memory)
        record = script_runner.ScriptRunRecord(
            run_id=run_id,
            workflow_name=spec.name,
            state=RunState.RUNNING,
            cancelled=False,
            current_step_id=None,
            step_states={},
            process=None,
            generation="1",
            started_at=started_at,
            finished_at=None,
            tier="script",
            working_directory=root,
            caller_id=body.caller_id,
        )
        tier = "script"
    else:
        # Step 4 — reserved-mode guard (OR-3): the prepared YAML entry skips the
        # blocking path's pre-drive reserved-mode rejection, so the handler runs it
        # here and maps NotBuiltYetError -> 501 pre-journal.
        if spec.mode != "sequential":
            try:
                workflow_service._dispatch_reserved_mode(spec)
            except NotBuiltYetError as e:
                raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(e))
        # The reserved step-call guard, beside it for the same reason: the blocking
        # path refuses an ``assign`` / ``send_message`` step in ``start_run``, and this
        # path must refuse it before the insert below, so no row exists for it.
        # Likewise a reserved step field (the loop fields).
        try:
            workflow_service._refuse_reserved_calls(spec)
            workflow_service._refuse_reserved_step_fields(spec)
        except NotBuiltYetError as e:
            raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(e))
        # Step params against the params each step's profile declares, beside the
        # call guard for the same reason: the blocking path refuses them in
        # ``start_run``, and this path must refuse them before the insert below.
        try:
            await asyncio.to_thread(step_params.refuse_step_param_errors, spec)
        except StepParamError as e:
            raise HTTPException(status_code=422, detail=str(e))
        # Step 5 — the awaited HARD ATOMIC durable insert (INV-1, TR-1): the run row
        # AND its seeded step rows commit in ONE transaction, so a failure leaves
        # NEITHER (no phantom RUNNING row). Its failure aborts with 500 + NO 202.
        try:
            await asyncio.to_thread(
                workflow_journal.insert_run_with_steps,
                run_id,
                spec.name,
                spec.model_dump_json(),
                payload,
                RunState.RUNNING.value,
                started_at,
                [(step.id, StepState.PENDING.value) for step in spec.steps],
                started_at,
                "yaml",
                "1",
                **_workflow_caller_kwargs(body.caller_id),
            )
        except sqlite3.IntegrityError:
            # Same TOCTOU → 409 mapping as the script arm above; ordered before the
            # generic sqlite3.Error arm because IntegrityError subclasses it.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"run id '{run_id}' already exists",
            )
        except sqlite3.Error as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"failed to durably record run '{run_id}': {e}",
            )
        # Step 6 — the live YAML record (step_states seeded from spec.steps).
        record = workflow_service.RunRecord(
            run_id=run_id,
            workflow_name=spec.name,
            spec=spec,
            inputs=resolved,
            state=RunState.RUNNING,
            current_step_id=None,
            cancelled=False,
            step_states={
                step.id: workflow_service.StepRunState(step_id=step.id) for step in spec.steps
            },
            started_at=started_at,
            caller_id=body.caller_id,
        )
        tier = "yaml"

    workflow_service.run_registry[run_id] = record

    # --- Step 7: schedule the fire-and-forget background drive (C2). ---
    # Via the registry helper, NOT a bare create_task: the Task must be strongly
    # referenced or it can be collected mid-drive (BG-1), and the drive itself is
    # admission-bounded (AB-1) inside the task.
    _schedule_background_drive(
        record,
        spec,
        run_id,
        tier,
        resolved,
        working_directory=root if tier == "script" else None,
    )

    # --- Step 8: ack 202. The insert (step 5) is awaited and durable before this,
    # so the instant this returns, get_run(run_id) finds the row (INV-1). ---
    return {"run_id": run_id, "state": RunState.RUNNING.value, "links": _run_links(run_id)}


@app.get("/workflows/runs/{run_id}", response_model=RunInspection)
async def get_workflow_run_endpoint(
    run_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> RunInspection:
    """Inspect a run: metadata, current state, and per-step projections (FR-5.1).

    Supersedes the pre-U3 ``get_run_status`` snapshot handler that #505 shipped at
    this same path (FR-5.5): that handler returned ``status_snapshot.model_dump()``,
    and every field of it is reproduced verbatim below, so the #505 status/result
    clients keep working byte-compatibly (BR-2, SEAM).

    U3 (issue #504) ENRICHES this endpoint IN PLACE to the ``RunInspection``
    shape — a UNION SUPERSET of the pre-U3 ``get_run_status`` snapshot, never a
    replacement (BR-2, SEAM). The authoritative run state / current step / step
    (id, state, attempts) still come from ``get_run_status`` UNCHANGED (so the
    #505 status/result clients that read those fields keep working, live-first
    and identical); U3 additionally overlays the durable run metadata
    (``workflow_name``, ``started_at``, ``finished_at``, ``tier``) and the U1
    per-step columns (``output_json``, ``error``, ``error_kind``,
    ``terminal_id``, ``reprompted``, ``call_fingerprint``).

    Journal-authoritative (NFR-DUR-1 / BR-1): ``get_run_status`` already falls
    back to ``_rebuild_record_from_journal`` on a cache miss, and the metadata /
    step enrichment reads the durable tables directly via ``get_run`` /
    ``get_steps`` — so a run is fully inspectable after a restart with
    ``run_registry`` cleared, and NO read path requires the registry to hold an
    entry. A never-acked or corrupt-snapshot run degrades to 404 exactly as
    ``get_run_status`` does today (BR-7).

    SCOPE-GATED (PR #526 review, BLOCKING): the enrichment puts every step's full
    ``output_json`` and ``error`` text in the response body, which makes this the
    single most payload-bearing read route on the run surface — strictly more so
    than ``/diagnostics``, whose excerpts are capture-gated while ``output_json``
    here is not. It therefore carries the same read-or-better gate as
    ``/diagnostics``, ``/events`` and ``/compare``: a FULL-route gate, not a
    per-field split, because a field split would still return ``output_json`` to
    an unscoped caller. Default-off is unchanged — with no IdP and no
    ``CAO_AUTH_LOCAL_TOKEN`` configured the dependency returns the full scope set
    and enforces nothing.
    Consequence for #505: its CLI/MCP status/result clients read this route (plus
    ``/events`` and ``/compare``) and must present a token carrying
    ``cao:read``/``cao:write``/``cao:admin`` once auth is enabled.

    PAYLOAD POSTURE CHANGED AT THIS PATH — read this before adding a caller
    (PR #526 review round 3, FR-4). Before the #504/#505 integration this path was
    answered by #505's ``RunStatus`` snapshot, which is documented payload-FREE:
    "Carries no per-step output or prompt (B3-SD-3)" —
    ``models/workflow_runtime.py``. The superseding ``RunInspection`` above is
    payload-BEARING. The union-superset resolution that merged the two handlers
    preserved every ``RunStatus`` field byte-compatibly, but it also widened what
    this route DISCLOSES, and that widening is deliberate (it is the enriched
    inspect feature FR-5.1 asks for) — not an oversight.

    Two consequences a reader must not have to infer:

    1. ``workflow_journal_capture_output`` does NOT govern these fields. That flag
       gates only the event-log output digest and the ``/diagnostics`` excerpts.
       ``_journal_step`` persists ``output_json`` and ``error`` on EVERY step
       transition regardless of it, because the resume path and
       ``{{steps.<id>.output.<field>}}`` templating read them back. So with capture
       at its default OFF, this route still returns step output and error verbatim.
       The same holds for ``steps[].result`` (the run view's Output tab): each
       settled step's final answer, parsed from its ``result_json`` envelope. That
       text is secret-redacted and capped at ``WORKFLOW_JOURNAL_RESULT_MAX_BYTES`` by
       ``build_envelope`` before it is stored, unlike ``output_json`` and ``error``.
       A missing or unparseable envelope reads as ``result: null``, never a 500.
    2. The ONLY protection is the scope dependency above, and it is INERT in the
       default deployment: with no IdP and no ``CAO_AUTH_LOCAL_TOKEN`` configured,
       ``require_any_scope`` returns the full scope set and enforces nothing. A
       local CAO server therefore
       serves step output and error text to any caller that can reach the port.

    ``steps[].terminal_id`` is set from the moment a step's terminal exists, so a
    caller can watch a running step through ``/steps/{step_id}/screen``.

    Deliberately documented rather than further gated: stripping the fields removes
    the feature, and gating them behind the capture flag would break resume and
    templating. If a stricter posture is wanted, it belongs in a change that also
    covers #505's CLI/MCP consumers of this route.
    """
    from cli_agent_orchestrator.services import workflow_journal, workflow_service

    # (1) Authoritative state/steps via the UNCHANGED existing seam. Raises
    #     KeyError -> 404 on a never-acked / corrupt-snapshot run (BR-7). This is
    #     the field set #505 reads; it is reused verbatim, never weakened.
    try:
        # OFF-LOOP too: on a registry cache miss this reads the journal itself
        # (the cold-read fallback / _rebuild_record_from_journal), so it is a
        # synchronous sqlite call on the same footing as the enrichment reads below.
        status_snapshot = await asyncio.to_thread(workflow_service.get_run_status, run_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown run '{run_id}'")

    # (2) Durable enrichment sources (journal-authoritative, no registry needed).
    #     OFF-LOOP: the journal DAL is synchronous sqlite, so every call runs in a
    #     worker thread. This route is `async def`, so a bare call would block the
    #     single event loop for the whole read — including the 250 ms SSE followers
    #     (``_EVENTS_FOLLOW_POLL_INTERVAL_S``). Matches the SSE and DELETE arms,
    #     which already wrap the same functions.
    run_row = await asyncio.to_thread(workflow_journal.get_run, run_id)
    step_rows = {
        row.step_id: row for row in await asyncio.to_thread(workflow_journal.get_steps, run_id)
    }

    # (3) Per-step UNION: the authoritative (id, state, attempts) baseline from
    #     the snapshot drives ordering and liveness; the durable StepRow columns
    #     overlay where present. A step whose journal write was swallowed still
    #     appears (from the snapshot) with None enrichment; a run whose snapshot
    #     carries no steps (e.g. a cold script-tier read) falls back to the
    #     durable rows so no step is silently dropped (UNION, not replace).
    steps: List[StepInspection] = []
    seen: set = set()
    for st in status_snapshot.steps:
        srow = step_rows.get(st.id)
        steps.append(
            StepInspection(
                id=st.id,
                state=st.state.value,
                attempts=st.attempts,
                output_json=srow.output_json if srow else None,
                error=srow.error if srow else None,
                error_kind=srow.error_kind if srow else None,
                terminal_id=srow.terminal_id if srow else None,
                reprompted=srow.reprompted if srow else None,
                call_fingerprint=srow.call_fingerprint if srow else None,
                result=_step_result_view(srow.result_json) if srow else None,
            )
        )
        seen.add(st.id)
    for step_id, srow in step_rows.items():
        if step_id in seen:
            continue
        steps.append(
            StepInspection(
                id=srow.step_id,
                state=srow.state,
                attempts=srow.attempts,
                output_json=srow.output_json,
                error=srow.error,
                error_kind=srow.error_kind,
                terminal_id=srow.terminal_id,
                reprompted=srow.reprompted,
                call_fingerprint=srow.call_fingerprint,
                result=_step_result_view(srow.result_json),
            )
        )

    # (4) Run metadata: journal-first (authoritative). The only case where the
    #     snapshot succeeds but the journal row is absent is a live record whose
    #     insert_run write was swallowed — fall back to the live registry record
    #     for its metadata so inspect still answers (a UNION fallback, not a
    #     registry dependency: the normal post-restart path uses run_row).
    if run_row is not None:
        workflow_name = run_row.workflow_name
        started_at = run_row.started_at
        finished_at = run_row.finished_at
        tier = run_row.tier
    else:
        record = workflow_service.run_registry.get(run_id)
        workflow_name = getattr(record, "workflow_name", "")
        started_at = getattr(record, "started_at", "") or ""
        finished_at = getattr(record, "finished_at", None)
        tier = getattr(record, "tier", "yaml")

    return RunInspection(
        run_id=status_snapshot.run_id,
        workflow_name=workflow_name,
        state=status_snapshot.state.value,
        current_step_id=status_snapshot.current_step_id,
        started_at=started_at,
        finished_at=finished_at,
        tier=tier,
        steps=steps,
    )


def _step_result_view(result_json: Optional[str]) -> Optional[StepResultView]:
    """Parse a step row's ``result_json`` envelope for the inspection, leniently.

    ``parse_envelope`` is total: NULL, malformed JSON and valid JSON of the wrong shape
    all read as ``None``, so a row from before the run view or a corrupt envelope gives
    ``result: null`` rather than failing the whole inspection.
    """
    from cli_agent_orchestrator.services.step_result import parse_envelope

    envelope = parse_envelope(result_json)
    if envelope is None:
        return None
    return StepResultView(
        text=envelope.last_message,
        status=envelope.status,
        truncated=envelope.truncated,
        redacted=envelope.redacted,
    )


# ---------------------------------------------------------------------------
# The run view's Terminal tab: a read-only live screen while a step runs, and its
# saved transcript after. Both resolve the terminal from the step's JOURNAL ROW,
# never from the request, and redact before they bound what they return
# (services/workflow_step_view.py). Neither attaches a client or sends input, so
# neither can resize the agent's window or type into it.
# ---------------------------------------------------------------------------
def _step_view_keys_or_400(run_id: str, step_id: str) -> None:
    """Validate both path keys with the shared key validator; a bad key is a 400."""
    from cli_agent_orchestrator.services.step_output_store import _validate_key_part

    try:
        _validate_key_part(run_id, "run_id")
        _validate_key_part(step_id, "step_id")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@app.get(
    "/workflows/runs/{run_id}/steps/{step_id}/screen",
    response_model=StepScreenView,
)
async def get_workflow_step_screen_endpoint(
    run_id: str,
    step_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> StepScreenView:
    """The live view of a running step: its screen as plain text, redacted (the run view).

    A read-only capture through the backend's ``get_history`` (tmux and herdr): no
    attach, no input, no resize. The web UI polls it about once a second while the
    step's Terminal tab is visible.

    ``400`` for a malformed ``run_id`` or ``step_id``; ``404`` for an unknown run or
    step, or a step with no terminal recorded; ``410`` once the step's terminal has
    ended, after which ``/transcript`` is the read. Same read-or-better scope gate as
    the other run read routes, inert with auth disabled.
    """
    from cli_agent_orchestrator.services import workflow_step_view

    _step_view_keys_or_400(run_id, step_id)
    try:
        terminal_id = await asyncio.to_thread(
            workflow_step_view.recorded_terminal_id, run_id, step_id
        )
        capture = await asyncio.to_thread(workflow_step_view.capture_screen, terminal_id)
    except workflow_step_view.StepTerminalNotFound as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except workflow_step_view.StepTerminalEnded as e:
        raise HTTPException(status_code=status.HTTP_410_GONE, detail=str(e))
    except Exception:
        # Identifiers only: the capture is agent output and stays out of the log line.
        logger.warning(
            "screen capture for run '%s' step '%s' failed", run_id, step_id, exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="failed to capture the step's screen",
        )
    return StepScreenView(
        terminal_id=capture.terminal_id,
        text=capture.text,
        truncated=capture.truncated,
        redacted=capture.redacted,
        captured_at=capture.captured_at,
    )


@app.get(
    "/workflows/runs/{run_id}/steps/{step_id}/transcript",
    response_model=StepTranscriptView,
)
async def get_workflow_step_transcript_endpoint(
    run_id: str,
    step_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> StepTranscriptView:
    """The saved transcript of a finished step, redacted (the run view).

    The last 256 KiB of ``<terminal_id>.scrollback``, which ``terminal_service`` writes
    when the step's terminal is torn down. Redacted before it is cut, so a secret split
    at the cut is never returned in part.

    ``400`` for a malformed ``run_id`` or ``step_id``; ``404`` for an unknown run or
    step, a step with no terminal recorded, or no transcript file: the step is still
    running, the run predates the run view, or the file was deleted after
    ``RETENTION_DAYS``. Same read-or-better scope gate as the other run read routes.
    """
    from cli_agent_orchestrator.services import workflow_step_view

    _step_view_keys_or_400(run_id, step_id)
    try:
        terminal_id = await asyncio.to_thread(
            workflow_step_view.recorded_terminal_id, run_id, step_id
        )
        transcript = await asyncio.to_thread(workflow_step_view.read_transcript, terminal_id)
    except (
        workflow_step_view.StepTerminalNotFound,
        workflow_step_view.TranscriptNotFound,
    ) as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception:
        logger.warning(
            "transcript read for run '%s' step '%s' failed", run_id, step_id, exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="failed to read the step's transcript",
        )
    return StepTranscriptView(
        terminal_id=transcript.terminal_id,
        text=transcript.text,
        truncated=transcript.truncated,
        redacted=transcript.redacted,
    )


# ---------------------------------------------------------------------------
# U4 (issue #504, events-follow SSE surface, FR-6) — additive to the U3 batch
# route below. #505's client follower (U10) consumes this SSE contract; the
# batch path stays byte-behavior-identical for existing callers.
# ---------------------------------------------------------------------------

# Live-follow poll cadence. The durable ``workflow_run_event`` table is TAILED on
# this interval (U2 publishes to no bus, so there is nothing to subscribe to);
# journal-tailing trades minimal latency for zero coupling to U2's emission path
# (BR-6, journal-authoritative). A future bus-push is an optimization layered on
# later, tied to the open capture-seam decision — explicitly out of U4's scope.
_EVENTS_FOLLOW_POLL_INTERVAL_S = 0.25

# Run states at which the follow stream replays what remains and CLOSES (BR-5):
# a run that has already ended must never leave a follower hanging on a
# possibly-swallowed terminal event.
#
# IMPORTED, not redefined (PR #526 review): this set also gates whether the DAL
# declares a trailing gap, so two independently-maintained copies could disagree
# about whether a run has ended — the SSE arm would close a run the journal still
# considered live, or vice versa. ``workflow_journal`` is the single Python source
# of truth; this alias keeps the local references readable.
_TERMINAL_RUN_STATES = _JOURNAL_TERMINAL_RUN_STATES


def _event_sse_frame(event: EventRow) -> str:
    """Serialize one durable ``EventRow`` as a named SSE frame (BR-1, ADR-3).

    ``id: <seq>`` is the per-run seq — the sole ordering authority — so a native
    ``EventSource`` sets ``Last-Event-ID`` to it automatically and a reconnect
    resumes EXACTLY after the last delivered seq, dedupe-free (BR-3). ``data`` is
    the full durable row as a JSON object, so every BR-1 minimum field (seq,
    run_id, event_type, step_id where applicable, state, ts) is present alongside
    the rest of #504's payload schema.
    """
    return f"event: {event.event_type}\ndata: {json.dumps(asdict(event))}\nid: {event.seq}\n\n"


def _gap_sse_frame(gap: GapMarker) -> str:
    """Serialize a declared sequence gap as a distinct ``event: gap`` frame (BR-4).

    A gap is DATA the API declares, not something the client infers from
    numbering: ``data`` carries ``{after_seq, before_seq, missing_count,
    reason}``. It carries no ``id:`` — a gap is synthesized at read time and owns
    no seq of its own; the surrounding event frames carry the reconnect cursor.
    """
    return f"event: gap\ndata: {json.dumps(asdict(gap))}\n\n"


def _run_absent_sse_frame(run_id: str) -> str:
    """Serialize the terminal 'this run does not exist' frame for the SSE arm.

    Emitted when ``get_run`` returns ``None`` — an id that never existed, or one
    removed by the DELETE endpoint or the retention sweep. Such a run can never
    reach a terminal state, so without this the follower would poll forever
    (an unbounded connection + poll cycle per typo'd id). Carries no ``id:``: it
    is synthesized at read time and owns no seq, so a reconnect cursor is
    unaffected.
    """
    return f"event: run_absent\ndata: {json.dumps({'run_id': run_id})}\n\n"


def _gap_identity(gap: GapMarker) -> Tuple[Optional[int], int, str]:
    """A declared gap's stable identity, for at-most-once emission per stream.

    ``read_events_with_gaps`` re-synthesizes the SAME trailing marker on every
    call while the run stays terminal, so the SSE follow loop — which reads twice
    on the terminal-transition pass (the poll read, then the drain read) — would
    otherwise declare one hole to the follower twice. Identity is the declared
    span plus the reason, not object identity: the markers are distinct instances
    built by separate reads.
    """
    return (gap.after_seq, gap.before_seq, gap.reason)


def _merge_ordered_sse_frames(
    events: List[EventRow],
    gaps: List[GapMarker],
    declared: Optional[set] = None,
) -> List[str]:
    """Interleave event + gap frames in seq/position order (business-logic-model).

    An INTERIOR ``GapMarker`` is synthesized between two adjacent stored rows, so
    its ``before_seq`` IS the seq of a delivered event; its frame is emitted
    immediately BEFORE that event, placing the declared hole exactly where it
    occurred in the stream (BR-4) rather than leaving the client to infer it from
    numbering.

    A gap's ``before_seq`` is NOT always a delivered event's seq, though: the
    TRAILING marker ``read_events_with_gaps`` synthesizes for a terminal run whose
    last append(s) were swallowed carries ``before_seq = high_water + 1``, a
    sentinel one past the last ALLOCATED seq that by construction matches no
    stored row (PR #526 review, BLOCKING). Matching gaps only against delivered
    events therefore DROPPED the "run ended, the last N events are lost" fault on
    the SSE arm entirely — the batch arm and the diagnostics bundle declared it,
    the live surface silently did not. Any gap left unmatched after the event
    drain is emitted as a standalone ``event: gap`` frame, in ``before_seq`` order,
    at the position it belongs: past every event in this batch.

    ``declared`` is an optional MUTABLE set of ``_gap_identity`` keys owned by the
    caller's stream; a gap already in it is not re-emitted, and every emitted gap
    is added to it. The follow loop passes one per connection so the trailing
    marker is declared exactly once even though two reads synthesize it. Omitted
    (the pure two-arg form) there is no cross-call state and every gap is emitted.
    """
    if declared is None:
        declared = set()
    gaps_by_before = {g.before_seq: g for g in gaps}
    frames: List[str] = []
    for event in events:
        gap = gaps_by_before.get(event.seq)
        if gap is not None and _gap_identity(gap) not in declared:
            frames.append(_gap_sse_frame(gap))
            declared.add(_gap_identity(gap))
        frames.append(_event_sse_frame(event))
    # Leftover drain: every gap whose before_seq bounded no delivered event —
    # emitted in before_seq order after the event frames. Most often that is the
    # trailing marker (before_seq = high_water + 1), but NOT always: a gap whose
    # bounding event fell outside this page (e.g. a leading hole, or a batch the
    # caller trimmed) is also unmatched, so its frame arrives here rather than at
    # its true position (PR #526 review fix cycle 1 — an earlier version of this
    # comment claimed a leftover gap is always past every event in the batch). The
    # drain is deliberately generic: an unmatched declaration reaching the follower
    # slightly out of position beats being swallowed, since the marker carries its
    # own after_seq/before_seq range and the client renders what the server says.
    for gap in sorted(gaps, key=lambda g: g.before_seq):
        if _gap_identity(gap) not in declared:
            frames.append(_gap_sse_frame(gap))
            declared.add(_gap_identity(gap))
    return frames


async def _follow_run_events(run_id: str, after_seq: Optional[int]) -> AsyncIterator[str]:
    """Async SSE generator: durable replay -> terminal guard -> live follow (FR-6).

    Journal-authoritative (BR-6): every frame is sourced from the durable
    ``workflow_run_event`` table via ``read_events_with_gaps`` and the run's
    terminal state from ``get_run`` — NO ``run_registry`` / in-memory-ring
    dependency, so a disconnected or late follower reconstructs entirely from the
    cursor. Three phases:

    1. **Durable replay** — read everything after ``after_seq`` and emit events +
       declared gaps interleaved in seq/position order (BR-3/BR-4).
    2. **Terminal-state guard (F-1, BR-5)** — after replay, check ``get_run``; if
       the run already ended (completed/failed/cancelled) or waits at a gate, CLOSE rather than enter
       live-follow. A run whose terminal event's append was swallowed must not
       leave the follower waiting forever.
    3. **Live-follow** — otherwise TAIL the durable table from the advancing
       cursor on a short poll, emitting new events/gaps and re-checking
       ``get_run`` for a terminal transition each pass; on a terminal transition
       it drains any final rows and closes.

    Cancel-safe: on client disconnect ``StreamingResponse`` throws
    ``GeneratorExit`` into this generator, which exits the loop cleanly — the DAL
    owns no long-lived resource (each poll opens and closes its own short-lived
    connection), so there is nothing to leak. The blocking DAL reads run via
    ``asyncio.to_thread`` so a slow DB op never blocks the event loop.
    """
    from cli_agent_orchestrator.services import workflow_journal

    cursor = after_seq

    # Every gap identity already declared on THIS connection. The trailing marker
    # is re-synthesized by every read of a terminal run, and the terminal
    # transition below reads twice (poll + drain), so without this the follower
    # would be told about one hole twice. Scoped per connection: a reconnect
    # legitimately re-declares, since the new stream has not seen it.
    declared_gaps: set = set()

    # Phase 1 — durable replay from the cursor.
    events, gaps = await asyncio.to_thread(workflow_journal.read_events_with_gaps, run_id, cursor)
    for frame in _merge_ordered_sse_frames(events, gaps, declared_gaps):
        yield frame
    if events:
        cursor = events[-1].seq

    # Phase 2 — terminal-state guard BEFORE live-follow (F-1, BR-5). The terminal
    # event itself (run.completed / run.failed / run.cancelled) is the final frame
    # already delivered in Phase 1 when its append succeeded; here we simply stop.
    run = await asyncio.to_thread(workflow_journal.get_run, run_id)
    if run is None:
        # ABSENT run: an id that never existed (a typo from curl or an agent), or
        # one the retention sweep / DELETE removed. There is no run that can ever
        # go terminal, so entering live-follow would pin this connection and a
        # poll cycle FOREVER. Declare the absence as a terminal frame and close,
        # so a follower learns why the stream ended instead of hanging. (The
        # batch arm answers the same case with an empty page; a stream cannot,
        # having already committed to 200 + text/event-stream in the response
        # header, so `event: run_absent` is the in-band equivalent.)
        yield _run_absent_sse_frame(run_id)
        return
    if run.state in _TERMINAL_RUN_STATES:
        # The run is terminal — but it may have BECOME terminal in the window
        # between the Phase 1 read above and this state read. In that window
        # Phase 1 saw a live run, so the terminal-only guard in
        # read_events_with_gaps deliberately declared nothing, and any event
        # appended in the window is not yet delivered. Returning bare here would
        # close the stream on a run whose trailing hole was never declared (and
        # drop those last events). One final drain read closes that window; on
        # the common path (already terminal at connect) it is a no-op re-read
        # whose gap is deduped by `declared_gaps`.
        events, gaps = await asyncio.to_thread(
            workflow_journal.read_events_with_gaps, run_id, cursor
        )
        for frame in _merge_ordered_sse_frames(events, gaps, declared_gaps):
            yield frame
        return

    # Phase 3 — live-follow: tail the durable table until the run goes terminal
    # (or the client disconnects, which raises GeneratorExit into this loop).
    try:
        while True:
            await asyncio.sleep(_EVENTS_FOLLOW_POLL_INTERVAL_S)
            events, gaps = await asyncio.to_thread(
                workflow_journal.read_events_with_gaps, run_id, cursor
            )
            for frame in _merge_ordered_sse_frames(events, gaps, declared_gaps):
                yield frame
            if events:
                cursor = events[-1].seq
            run = await asyncio.to_thread(workflow_journal.get_run, run_id)
            if run is None:
                # The run VANISHED mid-follow (DELETE endpoint or retention
                # sweep). Same reasoning as the Phase 2 absent guard: nothing
                # can ever go terminal now, so close instead of polling forever.
                yield _run_absent_sse_frame(run_id)
                return
            if run.state in _TERMINAL_RUN_STATES:
                # Drain any events appended between this poll's read and the
                # terminal projection landing, then close (BR-5). This read is
                # ALSO the one that can first see a trailing gap: the poll read
                # above may have run while the run was still live, when the
                # terminal-only guard in read_events_with_gaps deliberately
                # declares nothing. So a run that goes terminal mid-follow
                # declares its trailing hole here, before the stream closes.
                events, gaps = await asyncio.to_thread(
                    workflow_journal.read_events_with_gaps, run_id, cursor
                )
                for frame in _merge_ordered_sse_frames(events, gaps, declared_gaps):
                    yield frame
                return
    except GeneratorExit:
        # Client disconnected; StreamingResponse closed the generator. No
        # long-lived resource to release — just stop.
        return


@app.get("/workflows/runs/{run_id}/events", response_model=EventTimelinePage)
async def get_workflow_run_events_endpoint(
    run_id: str,
    request: Request,
    after_seq: Optional[int] = Query(
        default=None,
        ge=0,
        description=(
            "Replay cursor: return only events with seq strictly greater than "
            "this value. Omitted -> from the start of the timeline. Takes "
            "precedence over the Last-Event-ID header on the SSE stream (BR-3). "
            "Must be >= 0: seqs start at 1, so 0 is the from-start cursor and a "
            "negative value is meaningless. Bounded here (422) because an "
            "unbounded negative cursor USED TO fabricate a phantom gap on a "
            "healthy run; the reader also clamps defensively (BR-4)."
        ),
    ),
    limit: Optional[int] = Query(
        default=None,
        ge=1,
        description=(
            "Reserved page-size hint. The durable read is already seq-ordered and "
            "bounded per run; accepted for forward compatibility with paged / "
            "live-follow reads (U4) and applied as a trailing cap when supplied. "
            "Applies to the BATCH arm only."
        ),
    ),
    stream: bool = Query(
        default=False,
        description=(
            "Content-negotiation override: force the SSE live-follow arm even "
            "when the Accept header is not text/event-stream. Equivalent to "
            "sending Accept: text/event-stream."
        ),
    ),
    last_event_id: Optional[str] = Header(
        default=None,
        alias="Last-Event-ID",
        description=(
            "Native EventSource reconnect cursor for the SSE arm. When set and "
            "?after_seq= is not, the stream resumes strictly after this seq. "
            "?after_seq= takes precedence when both are supplied (BR-3)."
        ),
    ),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Any:
    """Read a run's ordered event timeline — BATCH page OR live SSE follow (FR-5.2/FR-6).

    Content-negotiated on the SAME path (the U3-marked seam; U4 EXTENDS, does not
    rewrite): ``Accept: text/event-stream`` (or ``?stream=true``) selects the SSE
    live-follow arm; any other Accept returns the U3 batch ``EventTimelinePage``
    JSON UNCHANGED. Existing batch callers (Accept ``*/*`` or ``application/json``,
    no ``?stream=``) are byte-behavior-identical.

    Both arms call U1's ``read_events_with_gaps(run_id, cursor)`` — events are
    seq-ordered (seq is the sole ordering authority), deterministic and dedupe-free
    (BR-3); declared sequence holes travel WITH the events as ``GapMarker``s rather
    than being renumbered away (BR-4). Journal-authoritative (NFR-DUR-1): answered
    entirely from the durable ``workflow_run_event`` table with no ``run_registry``
    dependency, so a run's full timeline is replayable after a restart.

    **Batch arm:** ``after_seq`` is the replay cursor (events with seq > after_seq);
    omitted reads from the start; beyond the current max -> an empty page
    (``next_after_seq=None``), a caught-up follower NOT an error (BR-6).
    ``next_after_seq`` is the max seq returned, the reconnect cursor.

    **SSE arm (FR-6):** durable replay from the resume cursor -> a terminal-state
    guard that closes an already-ended run (F-1, BR-5) -> live-follow tailing the
    durable table until the run goes terminal or the client disconnects. The resume
    cursor is ``?after_seq=`` (preferred) or the ``Last-Event-ID`` header
    (``?after_seq=`` wins when both are present, BR-3). Each event frame carries
    ``id: <seq>`` so a native ``EventSource`` reconnect is exact and dedupe-free.

    SCOPE-GATED (PR #526 review, BLOCKING): the timeline carries per-event
    ``error_kind`` / ``reason`` / ``validation_result`` / ``output_ref`` and the
    terminal-offset coordinates that address captured terminal output, so it is a
    payload-bearing read like ``/diagnostics`` and takes the same read-or-better
    gate. The gate applies to BOTH arms — batch and SSE — because the dependency
    resolves before the arm is chosen. Default-off is unchanged. Consequence for
    #505: its follower client must present a scoped token once auth is enabled.
    """
    from cli_agent_orchestrator.services import workflow_journal

    # Content negotiation: SSE only when explicitly requested (Accept:
    # text/event-stream or ?stream=true). A generic Accept (*/*, application/json)
    # keeps the byte-identical batch path so existing callers are unaffected.
    accept = request.headers.get("accept", "")
    if stream or "text/event-stream" in accept.lower():
        from fastapi.responses import StreamingResponse

        # Resume cursor precedence: ?after_seq= wins; else the Last-Event-ID
        # header (a native-EventSource reconnect). A malformed header is ignored
        # (replay from the start) rather than 400-ing a reconnecting client.
        effective_after_seq = after_seq
        if effective_after_seq is None and last_event_id is not None:
            try:
                effective_after_seq = int(last_event_id)
            except ValueError:
                effective_after_seq = None
        return StreamingResponse(
            _follow_run_events(run_id, effective_after_seq),
            media_type="text/event-stream",
        )

    # BATCH arm — byte-behavior-identical for existing callers. The DAL call runs
    # OFF-LOOP (synchronous sqlite in an `async def`); the SSE arm above already
    # wraps the same function, so leaving this one bare made the two arms of ONE
    # route disagree on event-loop discipline.
    events, gaps = await asyncio.to_thread(
        workflow_journal.read_events_with_gaps, run_id, after_seq
    )
    if limit is not None and len(events) > limit:
        events = events[:limit]
        # Gaps beyond the trimmed window are dropped so a returned gap never
        # points past the last delivered event (the cursor advances page-by-page).
        last_seq = events[-1].seq if events else (after_seq or 0)
        gaps = [g for g in gaps if g.before_seq <= last_seq]
    next_after_seq = events[-1].seq if events else None
    return EventTimelinePage(events=events, gaps=gaps, next_after_seq=next_after_seq)


# ---------------------------------------------------------------------------
# U6 (issue #504) — run comparison + diagnostic bundle (FR-8, FR-9). Two
# read-only export routes over the DURABLE journal. Both register BEFORE the
# ``/workflows/{name}`` catch-all (FR-6.5, BR-7) and are pinned by
# ``test_workflow_route_ordering``. Both are answered from U1's DAL
# (``get_run`` / ``get_steps`` / ``read_events_with_gaps``) with NO
# ``run_registry`` dependency (journal-authoritative, BR-6 / FR-9.2), so both
# reconstruct fully after a restart. No new persistence, no edit to any U1/U2/
# U3/U5/U7 function — additive routes only.
# ---------------------------------------------------------------------------
def _events_by_step(events: List[EventRow]) -> Dict[str, List[EventRow]]:
    """Group a run's seq-ordered events by ``step_id`` (run-level events dropped).

    The events arrive seq-ordered from ``read_events_with_gaps`` (seq is the sole
    ordering authority), so each per-step list stays seq-ordered — ``_last_non_null``
    can rely on later-in-list meaning later-in-time.
    """
    grouped: Dict[str, List[EventRow]] = {}
    for e in events:
        if e.step_id is None:
            continue
        grouped.setdefault(e.step_id, []).append(e)
    return grouped


def _last_non_null(events: List[EventRow], attr: str) -> Optional[str]:
    """Return the last non-null value of ``attr`` across a step's seq-ordered events.

    "Last" = the value the step ran under at its final recorded transition (e.g. a
    provider/agent that changed across a retry surfaces the last one). ``None`` when
    no event recorded the field (e.g. a swallowed append).
    """
    value: Optional[str] = None
    for e in events:
        v = getattr(e, attr)
        if v is not None:
            value = v
    return value


def _step_duration_ms(events: List[EventRow]) -> Optional[int]:
    """Sum a step's event ``elapsed_ms`` (durations are DERIVED, never persisted).

    ``None`` when no event carried an ``elapsed_ms`` — distinguishing "took zero
    measurable time" (sum 0) from "no duration recorded" (None).
    """
    total = 0
    seen = False
    for e in events:
        if e.elapsed_ms is not None:
            total += e.elapsed_ms
            seen = True
    return total if seen else None


def _distinct_output_refs(events: List[EventRow]) -> List[str]:
    """The distinct ``output_ref`` references a step's events carry (first-seen order).

    Reference-level (BR-2): the ``output_ref`` STRINGS, never the payloads they
    point at. Deterministic first-seen order so a diff is stable across reads.
    """
    refs: List[str] = []
    for e in events:
        if e.output_ref is not None and e.output_ref not in refs:
            refs.append(e.output_ref)
    return refs


def _build_step_side(step_row: StepRow, step_events: List[EventRow]) -> StepComparisonSide:
    """Assemble one run's per-step comparison side (FR-8.1).

    ``attempts`` / ``state`` / ``error_kind`` / ``reprompted`` come from the durable
    ``StepRow`` projection (the failure/retry behaviour); ``duration_ms`` /
    ``provider`` / ``agent_profile`` / ``validation`` are derived from the step's
    events. All datum-level ``None``s are honest gaps, never zeroed.
    """
    return StepComparisonSide(
        attempts=step_row.attempts,
        duration_ms=_step_duration_ms(step_events),
        provider=_last_non_null(step_events, "provider"),
        agent_profile=_last_non_null(step_events, "agent_profile"),
        validation=_last_non_null(step_events, "validation_result"),
        state=step_row.state,
        error_kind=step_row.error_kind,
        reprompted=step_row.reprompted,
    )


@app.get("/workflows/runs/{run_id}/compare", response_model=RunComparison)
async def compare_workflow_runs_endpoint(
    run_id: str,
    against: str = Query(
        ...,
        description=(
            "The run id to compare the path run against. Both runs are loaded "
            "from the durable journal; an unknown/deleted id on either side is a "
            "404, never a partial silent compare (BR-8)."
        ),
    ),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> RunComparison:
    """Compare two runs by aligned step (FR-8.1, business-logic-model Algorithm 1).

    Loads BOTH runs from the durable journal (``get_run`` / ``get_steps`` /
    ``read_events_with_gaps``) — journal-authoritative, no ``run_registry``
    dependency, so a comparison is answerable after a restart. Steps are aligned by
    ``step_id`` (deterministically sorted). Per aligned step the response juxtaposes,
    for the baseline (``a``) and compare (``b``) run: attempts, derived duration
    (summed event ``elapsed_ms``), provider + agent config, validation outcome, and
    the state/error_kind/reprompted failure-retry behaviour. A step present in only
    one run is surfaced as ``added`` (only in the compare run) or ``removed`` (only
    in the baseline), NEVER silently dropped (BR-1). Output/artifact differences are
    reported at the ``output_ref`` REFERENCE level (BR-2), never by diffing payloads.

    Unknown/deleted ``run_id`` (baseline) or ``against`` (compare) -> 404 for that
    side (BR-8): the comparison never partially succeeds against a missing run.
    Registered before the ``/workflows/{name}`` catch-all (FR-6.5) — a 2-segment
    ``/workflows/runs/...`` path structurally unmatched by the single-segment
    catch-all, pinned by ``test_workflow_route_ordering``.

    SCOPE-GATED (PR #526 review, BLOCKING): the comparison exposes both runs'
    per-step ``error_kind`` / validation outcomes and their ``output_ref``
    references, so it is a payload-bearing read like ``/diagnostics`` and takes
    the same read-or-better gate. Default-off is unchanged. Consequence for #505:
    a scoped token is required once auth is enabled.
    """
    from cli_agent_orchestrator.services import workflow_journal

    # Both sides loaded from the durable journal; a missing run on EITHER side is a
    # 404, not a partial silent compare (BR-8). No run_registry lookup (BR-6).
    #
    # OFF-LOOP, PER CALL (six awaits). This route is the heaviest reader in the
    # family — it reads two runs' full event sets — so a bare synchronous call
    # stalls the event loop for the whole comparison. Deliberately NOT an
    # `asyncio.gather` over the six: the two `get_run` calls are separated by their
    # own 404 raises, and short-circuiting on the FIRST missing run is the existing
    # BR-8 contract. Gathering would change which 404 fires and would read the
    # second run's rows for a request that is already a 404.
    baseline_run = await asyncio.to_thread(workflow_journal.get_run, run_id)
    if baseline_run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown run '{run_id}'")
    compare_run = await asyncio.to_thread(workflow_journal.get_run, against)
    if compare_run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"unknown run '{against}' (compare target)",
        )

    a_steps = {s.step_id: s for s in await asyncio.to_thread(workflow_journal.get_steps, run_id)}
    b_steps = {s.step_id: s for s in await asyncio.to_thread(workflow_journal.get_steps, against)}
    a_events, _a_gaps = await asyncio.to_thread(workflow_journal.read_events_with_gaps, run_id)
    b_events, _b_gaps = await asyncio.to_thread(workflow_journal.read_events_with_gaps, against)
    a_by_step = _events_by_step(a_events)
    b_by_step = _events_by_step(b_events)

    steps: List[StepComparison] = []
    output_diffs: List[OutputDiff] = []
    # Union of step ids from BOTH runs, sorted for a deterministic, stable export.
    for step_id in sorted(set(a_steps) | set(b_steps)):
        a_row = a_steps.get(step_id)
        b_row = b_steps.get(step_id)
        a_side = _build_step_side(a_row, a_by_step.get(step_id, [])) if a_row else None
        b_side = _build_step_side(b_row, b_by_step.get(step_id, [])) if b_row else None
        if a_row is not None and b_row is not None:
            status_ = "aligned"
        elif b_row is not None:
            status_ = "added"  # present only in the compare run
        else:
            status_ = "removed"  # present only in the baseline run
        steps.append(StepComparison(step_id=step_id, status=status_, a=a_side, b=b_side))

        # Reference-level output diff (BR-2): compare the distinct output_ref sets,
        # never the payloads. Emit a diff row only where the references differ.
        a_refs = _distinct_output_refs(a_by_step.get(step_id, []))
        b_refs = _distinct_output_refs(b_by_step.get(step_id, []))
        if a_refs != b_refs:
            output_diffs.append(OutputDiff(step_id=step_id, a_refs=a_refs, b_refs=b_refs))

    return RunComparison(
        baseline_run_id=run_id,
        compare_run_id=against,
        steps=steps,
        output_diffs=output_diffs,
    )


@app.get("/workflows/runs/{run_id}/diagnostics", response_model=DiagnosticBundle)
async def get_workflow_run_diagnostics_endpoint(
    run_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> DiagnosticBundle:
    """Export a run's troubleshooting bundle (FR-9, business-logic-model Algorithm 2).

    Assembles EVERY FR-9.1 section (BR-3) from the DURABLE journal alone — no
    ``run_registry`` dependency (BR-6 / FR-9.2), so the bundle is reconstructable
    after a restart and usable by a support user who was not at the machine:

    - ``spec_id`` = the run's workflow name; ``spec_content_hash`` = ``sha256`` of
      the durable ``workflow_run.spec_snapshot`` (there is no existing standalone
      spec-hash helper to reuse — ``workflow_spec_service`` hashes ``.py`` source
      inline, not a reusable function — so ``hashlib.sha256`` is used directly).
    - ``inputs`` = the run's ``inputs_json`` passed through U7's
      ``workflow_retention.sanitize_output`` (NFR-SEC-6 / BR-4). Inputs are durable
      run-row metadata (written at ``insert_run`` regardless of capture) so the
      section is always present — the capture gate below applies only to
      step-OUTPUT excerpts. NOTE: ``sanitize_output`` is size-limiting + control
      character hygiene, NOT secret redaction — a credential passed as a workflow
      input is returned verbatim here. That is why this route is scope-gated;
      do not describe this section as redacted.
    - ``events`` + ``gaps`` = the ordered event timeline with declared gaps
      (``read_events_with_gaps``); ``step_outcomes`` = per-step state + structured
      ``error_kind`` (always-on metadata, NFR-SEC-1, no free-text).
    - ``environment`` = the distinct provider / agent_profile / engine observed
      across the events (sorted).
    - ``references`` = terminal (id + byte offsets) and artifact (``output_ref``)
      REFERENCES only (BR-2 / FR-4.2) — no terminal-log content or artifact payload
      is inlined (resolving a range is U5's read path, called by a consumer later).
    - ``excerpts`` = retention-safe, size-limited step-output excerpts, present
      ONLY when output capture is enabled (BR-9); each funnels through
      ``sanitize_output`` (BR-5). With capture disabled (the default) the bundle is
      metadata + references only, no output text.

    Unknown ``run_id`` -> 404. Registered before the ``/workflows/{name}`` catch-all
    (FR-6.5), pinned by ``test_workflow_route_ordering``.
    """
    import hashlib

    from cli_agent_orchestrator.services import workflow_journal, workflow_retention

    # Journal-authoritative (BR-6): the run row comes from get_run, NOT the live
    # registry — a cleared registry (post-restart) does not affect this read.
    # OFF-LOOP: synchronous sqlite in an `async def` (see the SSE/DELETE arms).
    run_row = await asyncio.to_thread(workflow_journal.get_run, run_id)
    if run_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown run '{run_id}'")

    # spec identifier + content hash of the DURABLE snapshot (FR-9.1).
    spec_content_hash = hashlib.sha256(run_row.spec_snapshot.encode("utf-8")).hexdigest()

    # Inputs — the SINGLE redaction path (NFR-SEC-6 / BR-4): funnel through U7's
    # sanitize_output (the audit_log cap-and-mark idiom). Referenced as a module
    # attribute so a spy on workflow_retention.sanitize_output proves the choke point.
    inputs = workflow_retention.sanitize_output(run_row.inputs_json)

    # OFF-LOOP: this bundle reads the run's ENTIRE event set plus every step row,
    # so it is the second-heaviest reader after /compare.
    events, gaps = await asyncio.to_thread(workflow_journal.read_events_with_gaps, run_id)
    step_rows = await asyncio.to_thread(workflow_journal.get_steps, run_id)
    step_outcomes = [
        StepOutcome(step_id=s.step_id, state=s.state, error_kind=s.error_kind) for s in step_rows
    ]

    # Environment: distinct, sorted provider/agent/engine across the events.
    environment = BundleEnvironment(
        providers=sorted({e.provider for e in events if e.provider is not None}),
        agent_profiles=sorted({e.agent_profile for e in events if e.agent_profile is not None}),
        engines=sorted({e.engine for e in events if e.engine is not None}),
    )

    # References, not payloads (BR-2): terminal id + offsets, distinct artifact refs.
    terminals: List[TerminalReference] = []
    seen_terminals: set = set()
    for e in events:
        if e.terminal_id is None:
            continue
        key = (e.terminal_id, e.terminal_offset_start, e.terminal_offset_len)
        if key in seen_terminals:
            continue
        seen_terminals.add(key)
        terminals.append(
            TerminalReference(
                terminal_id=e.terminal_id,
                offset_start=e.terminal_offset_start,
                offset_len=e.terminal_offset_len,
            )
        )
    artifacts: List[str] = []
    for e in events:
        if e.output_ref is not None and e.output_ref not in artifacts:
            artifacts.append(e.output_ref)
    references = BundleReferences(terminals=terminals, artifacts=artifacts)

    # Excerpts — capture-gated (BR-9). With capture OFF (default), NO output text is
    # emitted; with capture ON, each step's output funnels through sanitize_output
    # (size-limited + redacted, BR-5 / NFR-SEC-4/6). Both the gate and the redactor
    # are referenced as module attributes so a test can toggle/spy them.
    capture_on = workflow_retention.capture_enabled()
    excerpts: List[BundleExcerpt] = []
    if capture_on:
        for s in step_rows:
            if s.output_json is not None:
                excerpts.append(
                    BundleExcerpt(
                        step_id=s.step_id,
                        excerpt=workflow_retention.sanitize_output(s.output_json),
                    )
                )

    return DiagnosticBundle(
        spec_id=run_row.workflow_name,
        spec_content_hash=spec_content_hash,
        inputs=inputs,
        events=events,
        gaps=gaps,
        step_outcomes=step_outcomes,
        environment=environment,
        references=references,
        excerpts=excerpts,
        capture_enabled=capture_on,
    )


@app.delete("/workflows/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_workflow_run_endpoint(
    run_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Response:
    """Explicitly delete a run and all its retained diagnostic data (FR-11 / NFR-SEC-5).

    Invokes U1's ``workflow_journal.delete_run`` cascade — the run row, its per-step
    projection rows, its events, its gates, and its high-water seq row are removed in one
    connection (U7 does NOT reimplement the cascade). The live ``run_registry`` cache
    entry (a non-authoritative rebuild of the same run, and itself retained
    diagnostic data for NFR-SEC-5) is evicted too, so a subsequent inspect does not
    re-serve the just-deleted run from the cache. After this, inspect (U3) / events
    (U3) / the step reads all return not-found/empty for the id.

    A 2-segment path under ``/workflows/runs/...`` — structurally unmatched by the
    single-segment ``/workflows/{name}`` catch-all regardless of registration order
    (FR-6.5), and pinned by ``test_workflow_route_ordering``. Idempotent: deleting an
    unknown run id is a well-defined no-op (``delete_run`` guarantees this, BR-3) and
    still returns 204 — a delete is never an error that faults other reads. A run
    that is still live (a known run in a non-terminal state) is REJECTED with 409:
    deleting it would leave the drive loop running with no way to cancel it and its
    later appends orphaned. Cancel first, then delete. The
    blocking sqlite cascade runs off the event loop (``to_thread``) so a slow DB op
    bounds its blast radius to this one request. ``run_id`` binds through
    parameterized SQL in the DAL (no injection surface), matching the pass-through
    posture of the sibling inspect/events/cancel/resume run routes.
    """
    from cli_agent_orchestrator.services import workflow_journal, workflow_service

    # Refuse to delete a run that is still LIVE (409). Deleting one removes the
    # run row and evicts the registry entry, but the drive loop keeps executing
    # with nothing left to reach it: cancel can no longer find the run, and the
    # loop's subsequent appends land as orphan event rows keyed off a run row
    # that no longer exists — unreachable by every read path AND by the
    # retention sweep, which both join through that row. So the delete would
    # create an uncancellable zombie plus unreclaimable storage. Cancel first,
    # then delete. Absent (None) stays a 204 no-op: idempotency is preserved
    # (BR-3), and only a KNOWN non-terminal run is rejected.
    run = await asyncio.to_thread(workflow_journal.get_run, run_id)
    if run is not None and run.state not in _TERMINAL_RUN_STATES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"run '{run_id}' is still {run.state}; cancel it before deleting "
                "(deleting a live run orphans its events and leaves it uncancellable)"
            ),
        )

    try:
        await asyncio.to_thread(workflow_journal.delete_run, run_id)
    # Surface a genuine DB failure; unknown id never lands here (BR-3).
    except Exception as e:  # noqa: BLE001
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"failed to delete run '{run_id}': {e}",
        )
    # Evict the non-authoritative live cache entry so the durable delete is
    # immediately visible to the cache-first read path (a stale entry would let
    # inspect re-serve the deleted run). Best-effort: absent id is a no-op.
    workflow_service.run_registry.pop(run_id, None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _json_or_none(output_json: Optional[str]) -> Optional[Dict[str, Any]]:
    """Parse a persisted step ``output_json`` blob, degrading a corrupt value to
    ``None`` rather than failing the whole result (U4, RR-3).

    Per-row corruption tolerance mirroring
    ``workflow_service._rebuild_record_from_journal``'s ``_record_from_json``: a
    single unparseable OR non-object ``output_json`` yields ``None`` for that one
    step's output (``StepResult.output`` is an ``Optional[Dict]``), never a 500 for
    the entire run result.
    """
    if output_json is None:
        return None
    try:
        data = json.loads(output_json)
    except (ValueError, TypeError):
        logger.debug("result assembly: dropping unparseable step output_json")
        return None
    if not isinstance(data, dict):
        logger.debug("result assembly: dropping non-object step output_json")
        return None
    return data


def _durable_error_kind(steps: List[Any]) -> Optional[str]:
    """Read the durable ``error_kind`` off the step projection, if present (U9, RP-1).

    The column-first path (ADR-5), and it is **LIVE**: ``StepRow`` carries ``error_kind``
    today, so this returns the first non-null durable kind found on a step and that value
    is authoritative over any inference (RP-1). ``_resolve_error_kind``'s inference floor
    (RP-2) now serves only pre-migration rows, whose column is null.

    CORRECTED (issue #583 Bolt 3, ``failure-classification``): this docstring previously
    said the helper was "INERT" because "``StepRow`` carries no ``error_kind`` attribute",
    and that the swap awaited #504. The column has landed. The claim mattered enough to fix
    here rather than leave to a later docs pass: this value is the durable step
    fallback after run state and the run-level kind. A reader who believed the
    old docstring would conclude the fallback runs on inference alone.

    Persistors emit ``error``, ``timeout``, ``cancelled``, ``provider_error`` and
    ``produces_failed``. A provider refusal
    remains recognised even though its diagnostic slug is not persisted.

    Reading via ``getattr(step, "error_kind", None)`` is kept rather than a direct attribute
    access, so the helper stays total against a pre-migration ``StepRow`` shape (RP-5).
    """
    for s in steps:
        durable = getattr(s, "error_kind", None)
        if durable:
            return str(durable)
    return None


def _resolve_error_kind(row: Any, steps: List[Any]) -> Optional[str]:
    """Resolve the terminal ``kind`` for an assembled ``WorkflowRunResult`` (U4 seam).

    U4 shipped the CALL SITE plus the ADR-5 inference FLOOR; U9 enriched this SAME
    function with column-first precedence (kept a single module-level function so
    the swap is confined, RP-5). Run state is now the OUTER decision, because a
    completed script may retain a failed step it caught deliberately:

    1. State-first (RP-4): COMPLETED or non-terminal -> ``None``; CANCELLED ->
       ``"cancelled"``. A retained step kind never changes the run-level verdict.
    2. FAILED, run-level column-first (PR #849 review): the terminal ``kind``
       persisted by the finalizer is authoritative, so a later unrelated exit is
       not misattributed to a caught provider_error/timeout step.
    3. FAILED, step fallback (RP-1) for pre-kind rows: a durable ``error_kind`` on
       the step projection wins authoritatively — the inference is NOT consulted.
    4. FAILED, inference fallback (RP-2, pre-migration rows only) — the RR-4 floor:
       a step error matching /timeout/i -> ``"timeout"``; otherwise ``"error"``.

    The timeout branch is a conservative case-insensitive substring match, never a
    parse, and no kind is ever fabricated for a completed/non-terminal run (RP-4).
    """
    from cli_agent_orchestrator.models.workflow_runtime import RunState

    try:
        run_state = RunState(row.state)
    except ValueError:
        return None

    if run_state == RunState.CANCELLED:
        return "cancelled"
    if run_state != RunState.FAILED:
        return None

    # FAILED only: the run-level terminal kind is authoritative when present.
    run_kind = getattr(row, "kind", None)
    if run_kind:
        return str(run_kind)

    # Legacy rows only: fall back to the durable step kind.
    durable = _durable_error_kind(steps)
    if durable is not None:
        return durable

    # Inference fallback (RP-2) — the ADR-5 floor for pre-migration rows.
    for s in steps:
        if s.error and re.search(r"timeout", s.error, re.IGNORECASE):
            return "timeout"
    return "error"


#: Resolved ``error_kind`` values that mean "the artifact is fine, the moment was not" (issue #583
#: Bolt 3, ``failure-classification``). A CLOSED set: anything outside it takes the
#: ``artifact_defect`` default AND logs, because an unrecognised kind is exactly the case where a
#: confident answer would be unearned. See ``_classify_failure``.
_TRANSIENT_ERROR_KINDS = frozenset({"timeout"})
_ARTIFACT_DEFECT_ERROR_KINDS = frozenset({"error", "provider_error", "produces_failed"})

#: The three classifications this surface can emit. ``diverged`` and ``decision_required`` belong to the
#: same vocabulary but are NOT here: both are live-call kinds returned as a 409 from the ``run_step``
#: route, and neither is persisted, so a read-time classification has no evidence to emit them from.
CLASSIFICATION_TRANSIENT = "transient"
CLASSIFICATION_ARTIFACT_DEFECT = "artifact_defect"
CLASSIFICATION_CANCELLED = "cancelled"


def _classify_failure(row: Any, error_kind: Optional[str]) -> Optional[str]:
    """Classify a terminal run by WHAT TO DO NEXT (issue #583 FR-10's second Pass criterion).

    FR-10 requires that "transient failures are distinguishable from artifact defects requiring a new
    run", and its Fail condition is that "the two failure classes are conflated". This function is the
    sole owner of that criterion.

    ``error_kind`` IS A CAUSE TAXONOMY AND THIS IS A NEXT-ACTION TAXONOMY, which is the whole reason
    the function exists rather than the endpoint simply surfacing ``error_kind``. Production persistors
    emit ``error``, ``provider_error``, ``produces_failed``, ``timeout``, or ``cancelled``; ``transient`` and ``artifact_defect`` describe what
    to do about those causes, and the mapping between them is a judgement rather than a rename.

    THE CANCELLED CHECK PRECEDES THE KIND, AND THE ORDER IS THE RULE. A run cancelled while a step was
    in flight carries BOTH ``state == CANCELLED`` and a step-level error, so reading the kind first
    would label a human's deliberate stop as a failure to diagnose — the conflation FR-10 forbids,
    arriving from a direction the requirement's wording does not anticipate. Ordered wrongly this
    returns a plausible ``transient`` rather than raising, so a test asserts the order by planting it.

    ``provider_error`` is a recognised ``artifact_defect`` with no warning. Its provider slug is
    not persisted, so an authentication refusal or unknown model cannot safely be called transient.
    Inspect the failing step's error; retry guidance needs the future persisted-slug taxonomy.

    A BARE ``error`` RESOLVES TO ``artifact_defect``, AND THAT IS A JUDGEMENT RATHER THAN A DEDUCTION.
    ``error`` is both the most common value and the least informative: a provider blip and a broken
    spec both land there. The two possible wrong answers are not symmetric — wrongly ``transient``
    sends the operator round a retry loop that cannot succeed, spending a provider call and teaching
    them nothing, repeatably; wrongly ``artifact_defect`` costs one inspection of a sound spec, after
    which they know more. So the default is the more useful wrong answer.

    **This default is the SOLE source of ``artifact_defect``.** The design originally also derived it
    from a recorded replay divergence — but nothing persists a divergence
    (``workflow_journal.raise``s ``ReplayDivergenceError``, and the ``run_step`` route's own comment
    records "The step is NOT settled: it never ran, so there is no outcome to record"). Without this
    default the field could only ever say ``transient`` or ``cancelled`` and FR-10 would be UNMET, so
    this is the first rule to revisit when richer error kinds are persisted.

    TOTAL BY CONTRACT: never raises, for any input shape. It runs inside the result assembly for a
    FAILED run — the request an operator makes precisely when something has already gone wrong — so
    trading a diagnosis for a classification would invert the point of the unit. This is the same
    degrade-don't-500 posture the endpoint already applies to a corrupt step ``output_json``.

    NEVER READS MESSAGE TEXT. ``services.md`` requires a caller to "branch on the field, never
    regex-scrape the message", and the same discipline applies inside: a classifier that never touches
    an error string cannot be steered by workflow-controlled content.

    Computed on read and persisted nowhere, so a later change to these rules re-labels historical runs.
    That is accepted and recorded; a persisted column was the considered alternative.
    """
    from cli_agent_orchestrator.models.workflow_runtime import RunState

    state = getattr(row, "state", None)
    if state == RunState.CANCELLED.value:
        return CLASSIFICATION_CANCELLED
    if state != RunState.FAILED.value:
        # COMPLETED, RUNNING, or a state outside the enum. No failure to classify, and no guess: the
        # field is simply absent, exactly as ``failure_envelope`` itself is absent for a success.
        return None

    if error_kind == "cancelled":
        return CLASSIFICATION_CANCELLED
    if error_kind in _TRANSIENT_ERROR_KINDS:
        return CLASSIFICATION_TRANSIENT
    if error_kind in _ARTIFACT_DEFECT_ERROR_KINDS:
        return CLASSIFICATION_ARTIFACT_DEFECT
    if error_kind is not None:
        # An UNRECOGNISED kind. The value returned is the same default a bare ``error`` gets, but the
        # reason is different and the difference must not be silent: under the CLI's action phrasing
        # this renders as "Fix the spec", a confident instruction derived from no evidence. A silent
        # fallback is indistinguishable from a correct classification, so an operator misled by one
        # would leave no trace. One record per classification, identifiers only — never the error text.
        logger.warning(
            "workflow failure classification: unrecognised error_kind %r for run %r; "
            "defaulting to %s",
            error_kind,
            getattr(row, "run_id", None),
            CLASSIFICATION_ARTIFACT_DEFECT,
        )
    return CLASSIFICATION_ARTIFACT_DEFECT


def _build_failure_envelope(
    row: Any, step_results: List[Any], run_id: str, error_kind: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Assemble the FR-7.1 failure envelope from journal state (U9, EF-1..EF-5).

    A presentation value object — NOT a persisted entity (EF-5). Returned only for a
    terminal-failed/cancelled run; a completed/non-terminal run yields ``None`` so a
    successful run's result stays byte-identical (NFR-3 stable ``--json``). Assembled
    purely from ``get_run`` + ``get_steps`` state, so it is answerable on the
    detached / post-restart path with no live registry entry (JP-1, FR-6.2). Fields:

    - ``failing_step`` — the first ``StepResult`` whose state is FAILED, else the
      run's ``current_step_id`` at failure (EF-1).
    - ``attempt`` — that step's ``attempts`` (EF-2).
    - ``error_kind`` — the ``_resolve_error_kind`` result (already resolved).
    - ``classification`` — ``transient`` / ``artifact_defect`` / ``cancelled``, derived from the run
      state and ``error_kind`` by :func:`_classify_failure` (issue #583 FR-10). A NEXT-ACTION value,
      where ``error_kind`` above is a CAUSE value; both are kept because they answer different
      questions.
    - ``terminal_reference`` — the ``run_id`` (the durable handle, EF-3).
    - ``next_command`` — a fixed literal hint keyed on the run id (EF-4, ST-1); the
      shape does not drift, so ``--json`` consumers can parse it across releases.
    """
    from cli_agent_orchestrator.models.workflow_runtime import RunState, StepState

    if row.state not in (RunState.FAILED.value, RunState.CANCELLED.value):
        return None

    failed = next((s for s in step_results if s.state == StepState.FAILED), None)
    if failed is not None:
        failing_step: Optional[str] = failed.id
        attempt: Optional[int] = failed.attempts
    else:
        # No FAILED step (e.g. a cancelled run) — fall back to the live step at
        # failure and read its attempt count when that row is present (EF-1/EF-2).
        failing_step = row.current_step_id
        match = next((s for s in step_results if s.id == failing_step), None)
        attempt = match.attempts if match is not None else None

    return {
        "failing_step": failing_step,
        "attempt": attempt,
        "error_kind": error_kind,
        # issue #583 Bolt 3 (``failure-classification``): FR-10's second Pass criterion. Placed INSIDE
        # this envelope rather than at top level, so a successful run's ``--json`` stays byte-identical
        # for free — the early return above already omits the whole key. Both inputs are already in
        # scope, so this adds no query and no parameter.
        "classification": _classify_failure(row, error_kind),
        "terminal_reference": run_id,
        "next_command": f"cao workflow result {run_id}",
    }


@app.get("/workflows/runs/{run_id}/result")
async def get_workflow_run_result_endpoint(
    run_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Return the complete retained ``WorkflowRunResult`` for a run (U4, FR-7.2).

    A two-segment path (safe at any declaration position, RO-2). Journal-authoritative
    (FR-6.2, A-5): the result is assembled purely from ``get_run`` + ``get_steps``,
    with NO dependency on a live ``run_registry`` entry — so a detached or
    post-restart run's full retained result is still answerable (RR-2). An absent
    run (``get_run`` is ``None``) is a 404 (RR-1). A single corrupt step
    ``output_json`` degrades to ``output=None`` for that step, not a 500 for the
    whole result (RR-3). ``kind`` is resolved through the single
    ``_resolve_error_kind`` seam (RR-4).

    U9 (FR-7.1): a terminal-FAILED/CANCELLED run additionally carries a
    ``failure_envelope`` (failing step, attempt, error kind, terminal reference,
    next-command hint), assembled from the same journal rows (JP-1). A
    COMPLETED/non-terminal run omits the key, so a successful run's ``--json`` shape
    stays byte-identical (NFR-3).

    NOT returned (PR #525 review): a run-level ``output``. The journal has no column
    for one, so the key was always null here; it is dropped rather than advertised.
    Per-step outputs are unaffected and still populate ``steps[].output``. A caller
    that needs a script run's run-level output must use the blocking
    ``POST /workflows/runs``, whose live return path carries it.
    """
    from cli_agent_orchestrator.models.workflow_runtime import (
        RunState,
        StepResult,
        StepState,
        WorkflowRunResult,
    )
    from cli_agent_orchestrator.services import workflow_journal

    row = workflow_journal.get_run(run_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown run '{run_id}'")

    steps = workflow_journal.get_steps(run_id)
    step_results = [
        StepResult(
            id=s.step_id,
            state=StepState(s.state),
            attempts=s.attempts,
            output=_json_or_none(s.output_json),
            error=s.error,
            # Issue #638: carry the durable structured kind onto the RESULT too, so
            # a cold read distinguishes a provider refusal from a crash or a
            # timeout exactly as the live run and the failure envelope do.
            error_kind=getattr(s, "error_kind", None),
        )
        for s in steps
    ]
    error_kind = _resolve_error_kind(row, steps)
    run_error = getattr(row, "error", None)
    result = WorkflowRunResult(
        run_id=row.run_id,
        workflow_name=row.workflow_name,
        state=RunState(row.state),
        steps=step_results,
        started_at=row.started_at,
        finished_at=row.finished_at,
        kind=error_kind,
        warnings=[run_error] if run_error else [],
    )
    body = result.model_dump()

    # PR #525 review: DROP the run-level ``output`` key from this route's body.
    # It was advertised in three places but STRUCTURALLY always None here: there is
    # no run-level output column on ``workflow_run`` and ``RunRow`` has no such
    # field, so a journal-assembled result has nothing to populate it from. (Only
    # the LIVE script-tier return path fills it — ``script_runner._finalize`` — which
    # the blocking route still returns, so the model field stays.) The pop is
    # explicit because Pydantic's ``model_dump`` emits defaulted fields: simply not
    # passing ``output=`` above leaves the key present as null, which is exactly the
    # false advertisement being removed. Advertising a field that can never carry a
    # value is worse than omitting it — a client feature-detecting on key presence
    # wires up a code path that can never fire.
    body.pop("output", None)

    # U9 (FR-7.1): attach the failure envelope ONLY for a terminal-failed/cancelled
    # run (a completed/non-terminal run keeps its byte-identical shape, NFR-3). The
    # envelope is assembled from journal state alone (JP-1), so it is present on the
    # detached / post-restart path with an empty registry.
    envelope = _build_failure_envelope(row, step_results, run_id, error_kind)
    if envelope is not None:
        body["failure_envelope"] = envelope
    return body


# --- Run artifacts: read a report file a run was TOLD to write ------------------------
#
# A workflow commonly takes an input such as ``report=/tmp/report.md`` and writes its
# deliverable there. These two routes let the web UI show that file without a shell.
#
# THREAT MODEL. This must not become an arbitrary file-read primitive, so a caller never
# supplies a path. It names an INPUT of an existing run; the path is whatever that run's
# durable ``inputs_json`` recorded at admission. The value is then only readable when its
# fully resolved target (``os.path.realpath``, so every symlink is followed) is a regular
# ``.md`` file DIRECTLY inside the artifact root (the system temp dir by default), and no
# larger than ``WORKFLOW_ARTIFACT_MAX_BYTES``. A symlink placed in the root that points
# elsewhere resolves outside it and is refused; ``O_NOFOLLOW`` on the open plus an
# ``fstat`` regular-file check close the swap-after-check window.
#
# What remains readable: a ``.md`` file in the temp dir whose path some caller with
# workflow-run scope chose as a run input. Starting a run already needs a scope at least
# as wide as reading one, and a run's agents can read the temp dir themselves, so the
# route grants no reach those callers lacked. Run-level outputs are not journaled (see
# the ``/result`` docstring), so only declared inputs are eligible.

WORKFLOW_ARTIFACT_MAX_BYTES = 256 * 1024
WORKFLOW_ARTIFACT_SUFFIX = ".md"


def _workflow_artifact_root() -> str:
    """The one directory artifact reads are confined to (resolved; tests monkeypatch it)."""
    import tempfile

    return os.path.realpath(tempfile.gettempdir())


def _run_input_values(run_id: str) -> Dict[str, Any]:
    """The run's recorded inputs as a dict; 404 for an unknown run, ``{}`` if unparseable."""
    from cli_agent_orchestrator.services import workflow_journal

    row = workflow_journal.get_run(run_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown run '{run_id}'")
    try:
        inputs = json.loads(row.inputs_json or "{}")
    except (TypeError, ValueError):
        return {}
    return inputs if isinstance(inputs, dict) else {}


def _confined_artifact_path(value: str) -> Optional[str]:
    """Resolved path when ``value`` names a ``.md`` directly in the artifact root, else None.

    Pure path arithmetic - no existence check, no read. An absent file is still a confined
    path (the caller reports 404 for it); a relative value is never confined, so a run
    started from some working directory cannot make this resolve against the server's.
    """
    if not os.path.isabs(value):
        return None
    resolved = os.path.realpath(value)
    if os.path.dirname(resolved) != _workflow_artifact_root():
        return None
    if not resolved.lower().endswith(WORKFLOW_ARTIFACT_SUFFIX):
        return None
    return resolved


@app.get("/workflows/runs/{run_id}/artifacts")
async def list_workflow_run_artifacts_endpoint(
    run_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """List the run inputs that name a readable report file (for the web UI's View report).

    Returns ``{"run_id", "artifacts": [{"input", "path", "available", "size"}]}``: one row per
    string input whose value passes the confinement rule of the artifact read (see the
    threat model above). ``path`` echoes the recorded input value, not the resolved
    target. ``available`` is true when the target exists as a regular file within the size
    cap, and ``size`` is its byte size (``None`` when absent). Unknown run -> 404.
    """
    inputs = await asyncio.to_thread(_run_input_values, run_id)
    artifacts: List[Dict[str, Any]] = []
    for name, value in inputs.items():
        if not isinstance(value, str):
            continue
        resolved = _confined_artifact_path(value)
        if resolved is None:
            continue
        size: Optional[int] = None
        available = False
        try:
            st = os.stat(resolved)
            if stat.S_ISREG(st.st_mode):
                size = st.st_size
                available = size <= WORKFLOW_ARTIFACT_MAX_BYTES
        except OSError:
            pass
        artifacts.append({"input": name, "path": value, "available": available, "size": size})
    return {"run_id": run_id, "artifacts": artifacts}


@app.get("/workflows/runs/{run_id}/artifacts/{input_name}")
async def get_workflow_run_artifact_endpoint(
    run_id: str,
    input_name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Return the text of the report file a run input names (see the threat model above).

    ``{"run_id", "input", "path", "size", "content"}``; ``content`` is UTF-8 with invalid
    bytes replaced. Errors: unknown run 404; ``input_name`` not a string input of the run
    400; value not a ``.md`` directly in the artifact root (after resolving symlinks) 403;
    no such regular file 404; larger than ``WORKFLOW_ARTIFACT_MAX_BYTES`` 413 - refused
    rather than truncated, so a reader never mistakes a prefix for the whole report.
    """
    inputs = await asyncio.to_thread(_run_input_values, run_id)
    value = inputs.get(input_name)
    if not isinstance(value, str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"'{input_name}' is not a string input of run '{run_id}'",
        )
    resolved = _confined_artifact_path(value)
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"input '{input_name}' does not name a {WORKFLOW_ARTIFACT_SUFFIX} file directly "
                "in the workflow artifact directory"
            ),
        )

    def _read() -> Dict[str, Any]:
        try:
            # O_NONBLOCK so a FIFO named like a report opens at once instead of blocking
            # this worker thread until a writer appears; the fstat check then refuses it.
            # It changes nothing for a regular file.
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(resolved, flags)
        except FileNotFoundError:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no such report file")
        except OSError:
            # O_NOFOLLOW refuses a symlink swapped in after the realpath check (ELOOP).
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="report file refused")
        # Check the descriptor before wrapping it: os.fdopen refuses a directory with
        # IsADirectoryError, which would surface as a 500 instead of a 404.
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no such report file")
        with os.fdopen(fd, "rb") as fh:
            if st.st_size > WORKFLOW_ARTIFACT_MAX_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=f"report is {st.st_size} bytes; the limit is {WORKFLOW_ARTIFACT_MAX_BYTES}",
                )
            data = fh.read(WORKFLOW_ARTIFACT_MAX_BYTES + 1)
        if len(data) > WORKFLOW_ARTIFACT_MAX_BYTES:
            # Grew between fstat and read: same refusal, never a silent prefix.
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"report exceeds the {WORKFLOW_ARTIFACT_MAX_BYTES}-byte limit",
            )
        return {
            "run_id": run_id,
            "input": input_name,
            "path": value,
            "size": len(data),
            "content": data.decode("utf-8", errors="replace"),
        }

    return await asyncio.to_thread(_read)


@app.post("/workflows/runs/{run_id}/cancel")
async def cancel_workflow_run_endpoint(
    run_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Cooperatively cancel a running workflow, or a run that waits at a gate (FR-5.4, U5 A5).

    Tier dispatch reads the LIVE ``run_registry`` record FIRST (BR-15) —
    ``getattr(record, "tier", "yaml")`` — because cancel's async/sync split is
    a property of which function to call on a live process. If absent
    (crash remnant or already-finalized), falls back to the durable journal
    (BR-16): absent row -> 404; terminal state -> 409; otherwise the row is a
    JOURNALED-BUT-NOT-LIVE run — no in-memory record for ``cancel_run`` (which
    only ever consults ``run_registry``) to flip, so this arm marks the journal
    row CANCELLED directly rather than calling ``cancel_run`` (which would
    unconditionally raise ``KeyError`` here and mask every crash-remnant cancel
    as a 404).

    U7 (issue #505, FR-9.1/FR-9.2) note: this is the route the 202 submit body's
    ``links.cancel`` (built by ``_run_links``) points at — the SAME acknowledged
    run id round-trips back here. It is the ONLY cancel handler; U7 adds no new
    route (NR-1). The registry-miss journal-fallback arm above is what makes a
    detached async-submitted run, or one whose registry entry was lost to a
    restart, still cancellable from the journal alone (journal-is-authoritative).
    """
    from cli_agent_orchestrator.models.workflow_runtime import RunState
    from cli_agent_orchestrator.services import script_runner, workflow_journal, workflow_service

    record = workflow_service.run_registry.get(run_id)
    # A run at a gate has no process to stop (issue #641), so its live record takes the
    # journal arm too. Nothing here awaits, so a resume that is being admitted sees the
    # cancelled row in its own check and is refused.
    if record is None or getattr(record, "state", None) == RunState.AWAITING_APPROVAL:
        row = workflow_journal.get_run(run_id)
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown run '{run_id}'"
            )
        try:
            row_state = RunState(row.state)
        except ValueError:
            row_state = None
        if row_state in (RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"run '{run_id}' is already {row.state}; cannot cancel",
            )
        finished_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # As in a cancel of a live run: a YAML run has no ``kind``.
        kind = "cancelled" if row.tier == "script" else None
        workflow_journal.update_run_state(run_id, RunState.CANCELLED.value, finished_at, kind=kind)
        if record is not None:
            record.state, record.finished_at = RunState.CANCELLED, finished_at
        return {"success": True, "run_id": run_id}

    if getattr(record, "tier", "yaml") == "script":
        record_state = getattr(record, "state", None)
        # A run that has ended (teardown or journal write in flight) is terminal for
        # cancel even while ``state`` still reads RUNNING, or the cancel would overwrite
        # the terminal row being written and leave the run resumable, which re-runs the
        # script (issues #1514 P1-1 and #1659).
        settled = record_state in (RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED)
        if settled or script_runner.script_run_is_settling(
            cast(script_runner.ScriptRunRecord, record)
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"run '{run_id}' is already "
                    f"{getattr(record_state, 'value', record_state) if settled else 'finishing'}"
                    "; cannot cancel"
                ),
            )
        await script_runner.cancel_script_run(
            cast(script_runner.ScriptRunRecord, record)
        )  # NEVER raises (BR-19)
        return {"success": True, "run_id": run_id}

    try:
        workflow_service.cancel_run(run_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown run '{run_id}'")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    return {"success": True, "run_id": run_id}


@app.post("/workflows/runs/{run_id}/resume")
async def resume_workflow_run_endpoint(
    run_id: str,
    body: Optional[ResumeRunRequest] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Resume a crashed/failed run, or one that waits at a gate, from its journal (FR-6.2, N6, U5 A4).

    Tier dispatch reads the run's **journaled** tier (``RunRow.tier``), NEVER
    by re-resolving a spec (BR-11) — the spec file may have moved/changed
    since the run started. Any ``tier`` value other than the literal string
    ``"script"`` routes to the YAML arm (U5-Q2=A, default-to-YAML). The YAML
    arm (``resume_from_last_completed``) is called UNCHANGED (FR-5.1). The
    script arm's typed-error catch order matches the boundary table: narrower
    ``ResumeNotAllowedError``/``ResumeCorruptError`` (both ``ValueError``
    subclasses) are caught BEFORE the bare ``ValueError`` arm.

    ``recovery-decision-intake`` (issue #583, FR-7) adds the optional
    ``decisions`` body field — the human's answer to a halted step. Three
    properties of how it is wired here are requirements, not preferences:

    * **Authorisation is INHERITED and not weakened** (SR-1). The scope
      dependency below is untouched: a decision travels ON this request, so
      supplying one already requires ``cao:write`` or ``cao:admin``. This unit
      adds no second path in.
    * **The decisions travel INTO the script arm's resume**, which applies them
      after its own admission gates and before the spawn (SC-3/BR-7). They are
      deliberately NOT applied here ahead of the call: this route cannot reject a
      live run — ``resume_script_run``'s gate 2 does — so a decision written here
      would be durable consent granted by a request that then returns 409.
    * **A ``ValueError`` from that call still lands on 400** (SR-4), because the
      call is inside the existing ``try`` and a bare ``ValueError`` is that arm. A
      mistyped ``step_id`` is a client error; a 500 would tell the operator to
      file a bug instead of fixing a typo.

    Decisions are rejected for a non-script run rather than applied (INV-3, "a
    decision never silently fails"): the replay gate that reads these states is
    consulted by the script tier alone, and the YAML resume unconditionally resets
    every non-completed step to ``PENDING`` and re-runs it — so a ``skip`` there
    would re-execute the very step the operator asked to skip, silently.
    """
    from cli_agent_orchestrator.services import script_runner, workflow_journal, workflow_service
    from cli_agent_orchestrator.services.launch_guard import PlanInputsChangedError

    decisions = body.decisions if body is not None else None

    row = workflow_journal.get_run(run_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown run '{run_id}'")

    if row.tier == "script":
        try:
            if decisions:
                result = await script_runner.resume_script_run(
                    run_id,
                    decisions=decisions,
                    **_workflow_caller_kwargs(body.caller_id if body is not None else None),
                )
            else:
                # Byte-identical to the pre-#583 call, so an ordinary resume cannot
                # regress on a code path it never enters.
                result = await script_runner.resume_script_run(
                    run_id, **_workflow_caller_kwargs(body.caller_id if body is not None else None)
                )
        except KeyError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown run '{run_id}'"
            )
        except approval_gate.PlanIdentityUnavailableError as e:
            # issue #583 Bolt 3, ``approval-enforcement-default``: 503, because the manifest already
            # on the row carries no readable identifier -- a CAO-side failure, not a permission
            # problem. MUST precede the base-class arm below for the same ordering reason as the two
            # start arms.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_approval_refusal_detail(e),
            )
        except approval_gate.PlanApprovalUnavailableError as e:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
        except approval_gate.PlanApprovalRequiredError as e:
            # issue #583 Bolt 2, ``approval-gate``: 403, and it must be caught HERE rather than left
            # to the arms below. ``PlanApprovalRequiredError`` is deliberately not a ``ValueError``
            # precisely so the trailing 400 arm cannot claim it, and not a ``ResumeNotAllowedError``
            # because 409 means "this run cannot be resumed" — a fact about the run — whereas this is
            # a fact about the plan, and the operator's next action is completely different.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=_approval_refusal_detail(e)
            )
        except PlanInputsChangedError as e:
            # issue #827 criterion 2's resume gate (ask 3 on PR #1051). 409 with the SAME
            # ``plan_inputs_changed`` kind the agent-step route uses at ``/terminals/run-step``,
            # because it is the same refusal about the same record -- a client that already handles
            # one needs no new branch for the other. This route had no arm for this error, so before
            # this it would have fallen through: not to the 400 below (``PlanInputsChangedError`` is
            # deliberately not a ``ValueError``) but out of the handler entirely, as a kind-less 500.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": str(e), "kind": "plan_inputs_changed"},
            )
        except workflow_service.ResumeNotAllowedError as e:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
        except workflow_service.ResumeCorruptError as e:
            raise HTTPException(status_code=422, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        return result.model_dump()

    if decisions:
        # The YAML arm honours no decision, so it refuses one instead of accepting it
        # and doing something else (see the docstring). Nothing is written on this path.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"run '{run_id}' is tier '{row.tier}'; recovery decisions apply to "
                f"script-tier runs only"
            ),
        )

    try:
        result = await workflow_service.resume_from_last_completed(
            run_id, **_workflow_caller_kwargs(body.caller_id if body is not None else None)
        )
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown run '{run_id}'")
    except workflow_service.ResumeNotAllowedError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except workflow_service.ResumeCorruptError as e:
        # 422 by literal code: the ``status`` alias name differs across Starlette
        # versions in the CI matrix; the integer is stable and warning-free.
        raise HTTPException(status_code=422, detail=str(e))
    except workflow_service.NotBuiltYetError as e:
        # A snapshot that sets a reserved step field (a loop field) is refused as a new
        # run would be, before anything is re-driven.
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except workflow_service.WorkflowEngineError as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))
    return result.model_dump()


@app.post("/workflows/runs/{run_id}/steps/{step_id}:replay")
async def replay_workflow_step_endpoint(
    run_id: str,
    step_id: str,
    body: Optional[StepReplayRequest] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Re-execute ONE step of a recorded run and return its live result (issue #640).

    Write-scoped because it creates a terminal and runs an agent — but READ-ONLY
    with respect to the run it replays: the service writes no journal row and emits
    no event for ``run_id``, so a completed or failed run can be re-probed step by
    step, repeatedly, without disturbing what it recorded.

    The step's prompt is resolved from the run's own journal (spec snapshot,
    resolved inputs, predecessor outputs); an optional ``prompt_override`` replaces
    the prompt TEMPLATE while keeping that resolution.

    Error taxonomy mirrors the resume route: unknown run or unknown step -> 404, an
    undeserializable spec snapshot -> 422, a script-tier run, an empty
    ``prompt_override``, or a prompt that cannot be resolved from the recorded
    predecessors -> 400. A step that FAILS is a 200 whose body carries ``error`` /
    ``error_kind`` (a failed step is data, not a transport fault).

    **The immutability guarantee has an audit consequence, accepted deliberately.**
    Writing no journal row and emitting no event is what makes replay safe on a
    recorded run — and it also means a replay execution is INVISIBLE to anything
    treating the journal or event stream as the execution audit log, and is not
    gated by plan approval (which gates run *starts*). That is consistent with CAO's
    local single-operator model; the service logs each replay at INFO, which is the
    trail. A deployment that needs replays audited should read those logs, not the
    journal.
    """
    from cli_agent_orchestrator.services import workflow_service

    try:
        return await workflow_service.replay_single_step(
            run_id,
            step_id,
            prompt_override=body.prompt_override if body is not None else None,
            **_workflow_caller_kwargs(body.caller_id if body is not None else None),
        )
    except KeyError as e:
        # The service distinguishes "unknown run" from "unknown step" in the message;
        # surface it rather than flattening both to the run-scoped default.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e.args[0]) if e.args else f"unknown run '{run_id}'",
        )
    except workflow_service.ResumeCorruptError as e:
        # 422 by literal code, matching the resume route's note on the ``status``
        # alias drifting across Starlette versions in the CI matrix.
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


# ── graph layer (U4, Issue #348) ────────────────────────────────────────
#
# Two routes over the provider/sink seams. There is ZERO branching over the
# provider or sink NAME (NFR-5): the only conditionals are try/except on
# registry-resolution outcome. Names resolve through get_provider/get_sink,
# which raise KeyError for an unregistered name (mapped to 404 here).


async def _project_graph_with_timeout(
    inst: GraphProvider,
    filters: Dict[str, Any],
    *,
    provider: str,
    timeout_s: float = GRAPH_PROJECTION_TIMEOUT_S,
) -> GraphView:
    try:
        return await asyncio.wait_for(inst.project(**filters), timeout=timeout_s)
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail={
                "message": f"graph projection timed out after {timeout_s:g} seconds",
                "kind": "graph_projection_timeout",
                "timeout_s": timeout_s,
                "provider": provider,
                "metadata": {"graph_projection_timeout": True},
            },
        )


def _upgrade_conflict(error: Exception, kind: str) -> HTTPException:
    """A 409 from the upgrade routes, as ``{message, kind}``.

    Three refusals share 409, and only ``stale_hash`` (the file changed after its
    preview) is fixed by reading the upgrade again. ``tier_collision`` (a ``.py``
    file with the same stem) and ``write_conflict`` (the file is not directly in the
    workflows folder) are not, so clients branch on ``kind`` instead of the message.
    """
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT, detail={"message": str(error), "kind": kind}
    )


# Declared after every ``/workflows/runs/...`` route: ``/workflows/{name}/upgrade`` would
# otherwise capture ``GET /workflows/runs/upgrade``, the inspection of a run named "upgrade".
@app.get("/workflows/{name}/upgrade")
async def preview_workflow_upgrade(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Show a YAML workflow's upgrade to the current format, without writing it.

    The body carries the file text and the upgraded text, both format numbers, the keys
    the upgrade removes, whether the file has comments (the upgraded text cannot keep
    them), and the ``content_hash`` that ``POST /workflows/{name}/upgrade`` requires.
    """
    from cli_agent_orchestrator.models.workflow import TierCollisionError
    from cli_agent_orchestrator.services import workflow_spec_service

    try:
        return workflow_spec_service.upgrade_preview(name)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown workflow '{name}'"
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except TierCollisionError as e:
        raise _upgrade_conflict(e, "tier_collision")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@app.post("/workflows/{name}/upgrade")
async def apply_workflow_upgrade(
    name: str,
    body: WorkflowUpgradeRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Write a YAML workflow's upgrade to the current format, as the preview showed it.

    The server recomputes the upgraded text from the file on disk. ``expected_hash``
    must be the preview's ``content_hash``, so a file edited since the preview is
    refused with 409 rather than upgraded unseen. The write goes through the same
    service function as ``PUT /workflows/{name}``. ``StaleSpecError`` and
    ``WorkflowWriteConflictError`` are ``ValueError`` subclasses, so their arms come first.
    """
    from cli_agent_orchestrator.models.workflow import StaleSpecError, TierCollisionError
    from cli_agent_orchestrator.services import workflow_spec_service

    try:
        return _yaml_write_body(workflow_spec_service.apply_upgrade(name, body.expected_hash))
    except (KeyError, workflow_spec_service.WorkflowNotFoundError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown workflow '{name}'"
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except StaleSpecError as e:
        raise _upgrade_conflict(e, "stale_hash")
    except TierCollisionError as e:
        raise _upgrade_conflict(e, "tier_collision")
    except workflow_spec_service.WorkflowWriteConflictError as e:
        raise _upgrade_conflict(e, "write_conflict")
    except workflow_spec_service.SpecPathRefusedError:
        logger.error("workflow upgrade refused unsafe spec path", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_WORKFLOW_AUTHORING_PATH_REFUSED_DETAIL,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except OSError:
        logger.error("workflow upgrade storage failed", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_WORKFLOW_AUTHORING_STORAGE_DETAIL,
        )


@app.get("/graph/{provider}")
async def get_graph_endpoint(
    provider: str,
    request: Request,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Project a provider's GraphView and return its wire shape.

    Scope-gated (D5 posture): when auth is enabled, any of
    ``cao:read`` / ``cao:write`` / ``cao:admin`` is required (read is the
    floor) — identical to ``/events``. This SUPERSEDES the original FR-12
    "UNGATED by design" wording: the graph carries private-scope
    structure, including contradiction-edge summaries of memory CONTENT, so
    an unauthenticated caller must not be able to read it (PR #424 review).

    Private tiers are REFUSED outright: a ``scope`` of ``session`` or
    ``agent`` is rejected with 400 even for an authed ``cao:read`` caller,
    mirroring ``/memory/export`` — the API surface never exposes private
    tiers (D5). All other query params (``scope_id`` and any extras) are
    forwarded to the provider as ``**filters``.

    Error taxonomy: unregistered provider -> 404; private-scope request or
    provider ValueError (e.g. a bad filter value) -> 400.
    """
    filters = dict(request.query_params)

    # Private-scope gate (D5): the graph route takes ``scope`` as a query
    # string, so compare its value against the private MemoryScope values.
    # Mirrors /memory/export's MemoryScope.SESSION/AGENT refusal. The check is
    # case-insensitive so ``scope=Session`` / ``scope=AGENT`` can't slip past;
    # only this local comparison is normalized — the raw value is still
    # forwarded to the provider in ``filters`` unchanged.
    requested_scope = filters.get("scope")
    if requested_scope is not None and requested_scope.lower() in (
        MemoryScope.SESSION.value,
        MemoryScope.AGENT.value,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"scope '{requested_scope}' is private and cannot be read via the graph API",
        )

    try:
        inst = get_provider(provider)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"unknown graph provider '{provider}'",
        )
    try:
        view = await _project_graph_with_timeout(inst, filters, provider=provider)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return view.to_dict()


@app.post("/graph/{provider}/export")
async def export_graph_endpoint(
    provider: str,
    body: GraphExportRequest,
    request: Request,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Project a provider's view and export it through a named sink (FR-12).

    Scope-gated (401 no/invalid token, 403 valid-but-insufficient). The
    serialized view is scanned by ``secret_gate`` BEFORE the sink is
    invoked; a hit rejects the export with 422 and the sink's ``export`` is
    never called. The 422 detail names only the matched PATTERN, never the
    matched bytes.

    Error taxonomy: unregistered provider or sink -> 404; secret hit -> 422;
    provider/sink ValueError -> 400; sink OSError (e.g. dest is an existing
    directory, permission denied, ENOSPC) -> 400 — a bad-dest-shape failure
    kept consistent with the ValueError mapping rather than leaking a 500.
    """
    filters = dict(request.query_params)
    try:
        prov = get_provider(provider)
        sink = get_sink(body.sink)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"unknown graph provider '{provider}' or sink '{body.sink}'",
        )

    try:
        view = await _project_graph_with_timeout(prov, filters, provider=provider)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    # Credential gate (ADR-5): scan the PARSED view; on a hit, reject before
    # the sink writes anything. secret_gate returns the pattern NAME, never
    # the matched bytes, so the detail is safe to surface. Not json.dumps then
    # scan: the default ensure_ascii=True turns an invisible character hiding
    # inside a credential prefix into a literal \u escape the gate cannot
    # strip, and the structured scan also keeps the key context a
    # SecretAccessKey value needs.
    hit = secret_gate.scan_json_for_secrets(view.to_dict())
    if hit is not None:
        raise HTTPException(
            status_code=422,
            detail=f"export rejected: secret pattern '{hit}' detected",
        )

    try:
        written_files = sink.export(view, body.dest, **body.options)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except OSError as e:
        # dest is an existing directory (IsADirectoryError), permission
        # denied, ENOSPC, etc. — a bad destination, mapped to 400 for
        # consistency with the ValueError branch rather than a bare 500.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"export failed writing to destination: {e}",
        )

    return {"written_files": written_files, "sink": body.sink, "dest": body.dest}


@app.get(
    HANDOFF_RESULTS_ROUTE,
    summary="Retrieve a durable handoff step result (issue #447)",
    description=(
        "Returns the persisted state and result for a handoff job identified by "
        "``job_id`` (generated by the MCP client and passed to ``POST /terminals/run-step`` "
        "in the ``job_id`` field). Use this to recover a result that was not delivered "
        "over the original request because the MCP transport timed out. "
        "Possible ``state`` values: ``running`` (step still in progress), "
        "``completed`` (result in ``last_message``), ``error`` (failure in ``error_message``)."
    ),
)
async def get_handoff_result_endpoint(
    job_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Retrieve a durable handoff step result by job_id (issue #447).

    Returns the persisted record when found; 404 when the job_id is unknown
    (either the caller never sent a job_id, or the record has been purged by
    the retention sweep). Scope-gated (PR #453 review finding 4): ``last_message``
    can carry worker output (prompts/secrets), so this follows the same
    ``require_any_scope`` posture as other content-serving GETs (``/events``,
    ``/memory/export``) rather than staying open. A no-op when auth is
    disabled (the default) — ``require_any_scope`` only enforces when an IdP
    is configured.
    """
    try:
        record = get_handoff_result(job_id)
    except Exception as exc:  # noqa: BLE001 — see the leak note below
        # A storage failure must never hand the job_id to the ASGI error logger.
        # This handler has no generic exception handler above it, so an escaping
        # SQLAlchemy DBAPI error (a locked SQLite file being the realistic case)
        # reaches uvicorn's ServerErrorMiddleware, which logs the whole traceback
        # to ``uvicorn.error`` -- and that traceback prints the bound parameters,
        # ``[parameters: ('<job_id>',)]``. The access-log filter in
        # ``utils/logging.py`` scrubs the request PATH and never sees this
        # surface, so the read path needs its own guard even though the write
        # path is already covered (PR #453 review, read-error path).
        # EXCEPTION CLASS NAME ONLY, and ``from None`` so nothing downstream can
        # walk ``__cause__``/``__context__`` back to the parameter-bearing error.
        logger.error(
            "get_handoff_result: lookup failed for job_id_prefix=%s (%s)",
            job_id[:8],
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Handoff result lookup failed; the record may still exist, retry shortly",
        ) from None
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Handoff result not found for job_id '{job_id}'",
        )
    return record


@app.delete("/terminals/{terminal_id}")
async def delete_terminal(
    request: Request,
    terminal_id: TerminalId,
    keep_if_enabled: bool = Query(
        default=False,
        description=(
            "Sent by the agent-side delete_terminal MCP tool (issue #1225). While "
            "terminal.keep_finished is on, an idle child terminal is KEPT instead of "
            "deleted and the response says until when. A convenience flag, not an "
            "identity check: any request without it deletes immediately, which is "
            "what every operator surface sends."
        ),
    ),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_ADMIN)),
) -> Dict:
    """Delete a terminal."""
    keep_note: Optional[str] = None
    if keep_if_enabled:
        try:
            outcome = await asyncio.to_thread(
                keep_service.keep_finished,
                terminal_id,
                reason="delete_terminal",
                registry=get_plugin_registry(request),
            )
        except Exception as exc:  # noqa: BLE001 — a keep failure falls back to the delete
            logger.warning("delete_terminal: keep decision for %s failed: %s", terminal_id, exc)
            outcome = keep_service.NOT_APPLICABLE
        if outcome.kept:
            return {
                "success": True,
                "kept": True,
                "kept_until": outcome.kept_until.isoformat() if outcome.kept_until else None,
                "keep_note": outcome.note,
            }
        keep_note = outcome.note
    try:
        # delete_terminal is fully synchronous: blocking tmux kills, a
        # full-history scrollback snapshot capture, and DB writes. Off the
        # loop so a stalled tmux/FIFO op bounds its blast radius to this one
        # request instead of wedging the whole server (issue #382 fixed this
        # for DELETE /sessions; the per-terminal path had the same hazard).
        success = await asyncio.to_thread(
            terminal_service.delete_terminal,
            terminal_id,
            registry=get_plugin_registry(request),
            end_reason="deleted",
        )
        if not success:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"cleanup deferred for terminal '{terminal_id}'; "
                    "retry delete after residual Grok processes exit"
                ),
            )
        if keep_note:
            return {"success": True, "keep_note": keep_note}
        return {"success": True}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete terminal: {str(e)}",
        )


@app.post("/terminals/{receiver_id}/inbox/messages")
async def create_inbox_message_endpoint(
    request: Request,
    receiver_id: TerminalId,
    sender_id: str,
    message: str,
    expect_reply: bool = False,
    wait_for_outcome: bool = False,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Store an inbox message, attempt its delivery, and report what happened to it.

    The answer's ``delivery`` is the outcome of this message's immediate
    attempt (reply-delivery-failure D5): ``delivered`` (the paste reached the
    terminal), ``queued`` (the receiver was not ready, a person typed there, or older messages were
    ahead), ``failed`` (nothing was typed) or ``uncertain`` (some or all of it
    may have been typed), or ``in_progress`` when the wait ran out first.
    ``failed`` and ``uncertain`` set ``success`` false and ``error``; such a
    message is marked failed and never retried by the server, because the
    sender now owns the retry. After ``in_progress`` a failure of the message
    is handled as a queued one (retry or notice). If the receiver is removed
    before delivery, the message can fail without a notice.

    The POST waits at most INBOX_IMMEDIATE_DELIVERY_WAIT (5 s) by default.
    ``wait_for_outcome=true`` raises the wait to INBOX_DELIVERY_OUTCOME_WAIT
    (45 s). A client that sets it must use an HTTP timeout longer than that
    wait, or it sees an error for a message that is stored and may still
    arrive. Clients that do not set it keep the short wait.
    """
    try:
        inbox_msg = create_inbox_message(
            sender_id,
            receiver_id,
            message,
            orchestration_type="send_message",
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create inbox message: {str(e)}",
        )

    # Edge bookkeeping is best-effort: the message is already stored, so a
    # failure here must not turn a successful send into an error the sender
    # would retry (which would deliver the message twice).
    try:
        await asyncio.to_thread(
            delegation_callback_service.on_send_message,
            sender_id=sender_id,
            receiver_id=receiver_id,
            message_id=inbox_msg.id,
            expect_reply=expect_reply,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Delegation edge update failed for {sender_id} -> {receiver_id}: {e}")

    # Attempt immediate delivery if the receiver is ready; if not, InboxService
    # delivers on its next IDLE status event or sweep. The edge rules ran
    # above, so a reply's in-flight mark exists before the delivery settles it.
    #
    # deliver_pending does blocking I/O (status reads, the paste, the submit
    # confirmation), so it runs on a worker thread. The answer waits for this
    # message's outcome, which is reported when the paste lands, not for the
    # confirmation, and only up to the wait chosen below. A sender held past
    # its own HTTP timeout (30s default, less for the web UI and the examples)
    # would be tempted to send the message again (PR #1004 review, P2-2), so
    # the long wait is for a client that asks for it. The attempt itself keeps
    # running in the background either way. The hand-off decides who reports a
    # failure: this POST while it waits, the queued path once it has answered
    # in_progress.
    wait_seconds = (
        INBOX_DELIVERY_OUTCOME_WAIT if wait_for_outcome else INBOX_IMMEDIATE_DELIVERY_WAIT
    )
    loop = asyncio.get_running_loop()
    settled = asyncio.Event()
    hand_off = DeliveryHandOff()

    def _on_outcome(message_id: int, outcome: DeliveryOutcome, error: Optional[str]) -> None:
        if message_id == inbox_msg.id and hand_off.offer(outcome, error):
            loop.call_soon_threadsafe(settled.set)

    delivery = asyncio.create_task(
        asyncio.to_thread(
            inbox_service.deliver_pending,
            receiver_id,
            registry=get_plugin_registry(request),
            on_outcome=_on_outcome,
            report_to_sender=inbox_msg.id,
            hand_off=hand_off,
        )
    )

    def _log_outcome(task: "asyncio.Task[int]") -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.warning(
                f"Immediate delivery attempt failed for {receiver_id}: {task.exception()}"
            )

    delivery.add_done_callback(_log_outcome)
    settled_wait = asyncio.create_task(settled.wait())
    try:
        await asyncio.wait(
            {delivery, settled_wait},
            timeout=wait_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        settled_wait.cancel()
    # The outcome offered so far decides, also when the bound passed at the
    # same moment; with none, a later failure of this message is handled as
    # queued, and the answer below says so.
    outcome = hand_off.abandon()
    error: Optional[str] = None
    if outcome is not None:
        delivery_value = _INBOX_DELIVERY_VALUES[outcome[0]]
        if outcome[0] == DeliveryOutcome.FAILED:
            error = outcome[1] or outcome[0].value
        elif outcome[0] == DeliveryOutcome.UNCERTAIN:
            # Some or all of the text may be in the terminal: lead with that, so
            # the sender checks before it sends the message again.
            error = (
                f"May have been delivered: {outcome[1] or outcome[0].value}. "
                "Check the receiver's terminal before you send it again."
            )
    elif delivery.done():
        # The attempt left this message alone, or raised (logged above).
        delivery_value = "queued"
    else:
        logger.debug(
            "Immediate delivery attempt for %s has no outcome after %ss; answering "
            "in_progress while it continues in the background",
            receiver_id,
            wait_seconds,
        )
        delivery_value = "in_progress"

    return {
        "success": error is None,
        "message_id": inbox_msg.id,
        "sender_id": inbox_msg.sender_id,
        "receiver_id": inbox_msg.receiver_id,
        "created_at": inbox_msg.created_at.isoformat(),
        "delivery": delivery_value,
        "error": error,
    }


# What the inbox POST answers for an outcome of its own message. RETRYING
# cannot reach a POST that still waits (its failures are never retried); it
# reads as queued should a caller of deliver_pending report one anyway.
_INBOX_DELIVERY_VALUES = {
    DeliveryOutcome.DELIVERED: "delivered",
    DeliveryOutcome.FAILED: "failed",
    DeliveryOutcome.UNCERTAIN: "uncertain",
    DeliveryOutcome.RETRYING: "queued",
}


@app.post("/terminals/{terminal_id}/inbox/messages/read")
async def mark_inbox_messages_read_endpoint(
    request: Request,
    terminal_id: TerminalId,
    body: MarkInboxReadBody,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict[str, Any]:
    """Mark messages that are pending for this terminal as read, so they are never typed.

    ``marked`` lists the ids this call marked. ``working`` is false when the
    terminal was not in the middle of a turn: then nothing was marked, and the
    messages are typed as usual. Repeating a call is harmless.
    """
    if await asyncio.to_thread(get_terminal_metadata, terminal_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Terminal '{terminal_id}' not found"
        )
    marked = await asyncio.to_thread(
        inbox_service.mark_read, terminal_id, body.ids, get_plugin_registry(request)
    )
    return {"marked": marked or [], "working": marked is not None}


@app.get("/terminals/{terminal_id}/inbox/messages")
async def get_inbox_messages_endpoint(
    terminal_id: TerminalId,
    limit: int = Query(default=10, le=100, description="Maximum number of messages to retrieve"),
    status_param: Optional[str] = Query(
        default=None, alias="status", description="Filter by message status"
    ),
    order: str = Query(
        default="asc",
        description="Order by created_at: asc (oldest first) or desc (newest first)",
    ),
    sender_id: Optional[str] = Query(
        default=None, description="Return only messages from this sender"
    ),
    after_id: Optional[int] = Query(
        default=None,
        ge=0,
        le=2**63 - 1,
        description="Return only messages with a higher id; order=asc then sorts by id",
    ),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> List[Dict]:
    """Get inbox messages for a terminal.

    Args:
        terminal_id: Terminal ID to get messages for
        limit: Maximum number of messages to return (default: 10, max: 100)
        status_param: Optional filter by message status ('pending', 'delivered', 'failed')
        order: Sort by created_at, 'asc' (default, oldest first) or 'desc' (newest first)
        sender_id: Optional filter returning only messages from this sender
        after_id: Optional cursor: only messages with a higher id, 'asc' then sorts by id

    Returns:
        List of inbox messages with id, sender_id, message, created_at, status and
        is_system_notice (true for a notice CAO itself wrote)
    """
    try:
        # Convert status filter if provided
        status_filter = None
        if status_param:
            try:
                status_filter = MessageStatus(status_param)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid status: {status_param}. Valid values: pending, delivered, failed",
                )

        if order not in ("asc", "desc"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid order: {order}. Valid values: asc, desc",
            )

        # Get messages using existing database function. ``limit`` applies after
        # ordering, so ``order=desc`` with a small limit returns the newest rows.
        messages = get_inbox_messages(
            terminal_id,
            limit=limit,
            status=status_filter,
            sender_id=sender_id,
            newest_first=order == "desc",
            after_id=after_id,
        )

        # Convert to response format
        result = []
        for msg in messages:
            result.append(
                {
                    "id": msg.id,
                    "sender_id": msg.sender_id,
                    "receiver_id": msg.receiver_id,
                    "message": msg.message,
                    "status": msg.status.value,
                    "created_at": msg.created_at.isoformat() if msg.created_at else None,
                    "is_system_notice": msg.is_system_notice,
                }
            )

        return result

    except HTTPException:
        # Re-raise HTTPException (validation errors)
        raise
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to retrieve inbox messages: {str(e)}",
        )


def _ws_input_refusal(
    terminal_id: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[TerminalInputBlockedError]]:
    """The terminal's row and the refusal for input to it, for ``/ws`` (#1074).

    ``(None, None)`` when the row is gone. Blocking DB and file I/O: callers
    to_thread it.
    """
    metadata = get_terminal_metadata(terminal_id)
    if not metadata:
        return None, None
    return metadata, terminal_service.terminal_input_refusal(terminal_id, metadata)


# Pane spawn mode: several agents are panes of one tmux window, and tmux keeps
# one active pane per window, not per client, so a browser terminal's keys go
# to whichever pane is active when tmux reads them. Input for such a window is
# serialised: a terminal holds its window's lock from selecting its pane until
# tmux has read every byte it wrote, so no other terminal can move the window's
# active pane while those bytes are in flight. Windows live only while a
# connection on that window holds one.
#
# Reading is not always delivering. tmux cannot tell a lone Escape from the
# start of an escape sequence, so it keeps a trailing ``\x1b`` as a partial key
# until its ``escape-time`` timer expires, and only then sends it to the pane
# that is active AT THAT TIME. It does the same with a trailing ``\x1b[`` or
# ``\x1b]`` (Alt+[ and Alt+]), which also start longer sequences, and, in the
# first seconds after a client attaches, with ``\x1bP`` (Alt+Shift+P): tmux reads
# it as the start of the reply to one of its own terminal queries, which
# xterm.js never answers, until that query times out. So a frame
# that ends in any of these leaves an "Escape hold" on its window: other
# terminals wait it out before they select a pane. The hold is not ended early
# by the sender's next frame, because those bytes can extend the partial key
# instead of resolving it (``\x1b`` then ``[``, ``\x1b[`` then ``1``), and
# tmux's timer keeps running from the first byte. The terminal that sent it
# does not wait: its own next bytes still go to its own pane.
# How long a writer waits for tmux to read its input before it lets the window
# go anyway (tmux stalled), and the poll step while it waits.
_WEB_INPUT_DRAIN_TIMEOUT_S = 2.0
_WEB_INPUT_DRAIN_POLL_S = 0.002
# The Escape hold when the backend cannot say how long its key timer is.
_WEB_INPUT_ESCAPE_HOLD_FALLBACK_S = 0.55
# Frame endings tmux keeps as a partial key: Escape, Alt+[, Alt+] and, just
# after an attach, Alt+Shift+P. Holding on the last one later too costs only a
# short wait for other terminals.
_WEB_INPUT_PARTIAL_KEYS = (b"\x1b", b"\x1b[", b"\x1b]", b"\x1bP")


class _WebInputWindow:
    """The input state that browser terminals on one shared window share."""

    __slots__ = ("lock", "hold_owner", "hold_until", "__weakref__")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.hold_owner: object = None
        self.hold_until = 0.0

    def _held_against(self, owner: object) -> float:
        """Seconds left on another terminal's Escape hold; 0 if none."""
        if self.hold_owner is None or self.hold_owner is owner:
            return 0.0
        return max(0.0, self.hold_until - time.monotonic())

    async def wait_for_hold(self, owner: object) -> None:
        """Wait out an Escape hold left by another terminal.

        Re-checked after each sleep: the owner extends its hold with each
        further frame that ends in a partial key.
        """
        while (remaining := self._held_against(owner)) > 0:
            await asyncio.sleep(remaining)

    @asynccontextmanager
    async def turn(self, owner: object):
        """The window's lock, taken once no other terminal's Escape hold is on.

        The hold is waited out WITHOUT the lock, so the terminal that left it
        can keep typing to its own pane meanwhile.
        """
        while True:
            await self.wait_for_hold(owner)
            await self.lock.acquire()
            if self._held_against(owner) == 0:
                break
            self.lock.release()  # a hold appeared while we queued; wait again
        try:
            yield
        finally:
            self.lock.release()

    def after_write(self, owner: object, raw: bytes, escape_hold_s: float) -> None:
        """Start or extend ``owner``'s hold if its frame left tmux a partial key.

        Any other frame leaves the hold to run out: it may have resolved the
        partial key, or extended it, and only tmux's timer tells which.
        """
        if raw.endswith(_WEB_INPUT_PARTIAL_KEYS):
            self.hold_owner = owner
            self.hold_until = time.monotonic() + escape_hold_s


_WEB_INPUT_WINDOWS: "weakref.WeakValueDictionary[str, _WebInputWindow]" = (
    weakref.WeakValueDictionary()
)


def _web_input_window(scope: str) -> _WebInputWindow:
    window = _WEB_INPUT_WINDOWS.get(scope)
    if window is None:
        window = _WebInputWindow()
        _WEB_INPUT_WINDOWS[scope] = window
    return window


def _pty_unread_bytes(slave_path: str) -> int:
    """Bytes written to the PTY that its reader (the tmux server) has not read.

    A slave that no longer opens has no reader left to misroute anything.
    """
    try:
        fd = os.open(slave_path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return 0
    try:
        buf = array.array("i", [0])
        fcntl.ioctl(fd, termios.FIONREAD, buf, True)
        return buf[0]
    except OSError:
        return 0
    finally:
        os.close(fd)


async def _wait_for_pty_drain(slave_path: str) -> bool:
    """Wait until tmux has read everything written to ``slave_path``'s PTY.

    The count does not see bytes still on their way into the line discipline,
    so it must read zero on two polls in a row. False on timeout.
    """
    deadline = time.monotonic() + _WEB_INPUT_DRAIN_TIMEOUT_S
    zeros = 0
    while time.monotonic() < deadline:
        await asyncio.sleep(_WEB_INPUT_DRAIN_POLL_S)
        if _pty_unread_bytes(slave_path) == 0:
            zeros += 1
            if zeros >= 2:
                return True
        else:
            zeros = 0
    return False


@app.websocket("/terminals/{terminal_id}/ws")
async def terminal_ws(websocket: WebSocket, terminal_id: str):
    """WebSocket endpoint for live terminal streaming via tmux attach.

    Security: This endpoint provides full PTY access (keystroke injection =
    RCE) and is gated by three checks before accept:

    * the peer IP must be in ``WS_ALLOWED_CLIENTS`` (loopback by default);
    * for browser callers, the ``Origin`` header must be same-origin with the
      request ``Host`` or in the trusted set (CWE-1385 cross-site WebSocket
      hijacking guard);
    * when the HTTP auth layer is enabled (``AUTH0_DOMAIN`` /
      ``CAO_AUTH_JWKS_URI`` set, or a standalone ``CAO_AUTH_LOCAL_TOKEN`` — see
      :func:`is_auth_enabled`), the handshake must carry a valid bearer token
      granting ``cao:write`` or ``cao:admin``. Keystroke injection is RCE;
      ``cao:read`` is not enough. HTTP ``POST /terminals/{id}/input`` already
      requires write. In local-token mode the bearer must equal the configured
      token, which carries the full scope set.

    Token scheme: browsers cannot set request headers on a WebSocket
    handshake, so the token is accepted from either ``Authorization: Bearer
    <token>`` (native clients) or a ``?token=<token>`` query parameter (the
    bundled web viewer). The token is verified exactly like the HTTP layer —
    RS256 signature, issuer, audience and expiry via the JWKS cache — and a
    missing/invalid token or one lacking ``cao:write`` (or ``cao:admin``)
    closes the handshake with code 4401 before accept. This closes the bypass
    where widening
    ``CAO_WS_ALLOWED_CLIENTS`` / ``CAO_WS_ALLOWED_ORIGINS`` for containers,
    devcontainers or Codespaces exposed full PTY control with no credential.
    Do NOT expose the server to untrusted networks (e.g. --host 0.0.0.0)
    without authentication.

    Provisional (#1074): a Kiro terminal whose identity CAO has not verified
    (``terminal_service.terminal_input_refusal``) gets output but no input. The
    attach is accepted, its output is forwarded, and each ``input`` frame is
    re-checked and dropped while the terminal is refused, so typing starts once
    its identity check passes. The attach is refused before accept, with 4409,
    only when CAO itself already reclaimed that untrusted runtime: an attach by
    the row's session and window names could then only reach another window.
    """
    # Reject connections from clients outside the configured allowlist.
    # Defaults to loopback; operators running cao-server inside a container can
    # extend the allowlist with the ``CAO_WS_ALLOWED_CLIENTS`` env var so the
    # host browser (reaching the container via a bridge IP) can attach.
    # A literal ``*`` in the allowlist disables the IP check (Codespaces /
    # devcontainers / remote setups where the WS client originates from an
    # IP the operator cannot enumerate ahead of time).
    #
    # A missing peer address fails CLOSED. The pinned uvicorn never produces
    # one on this path: it populates ``client`` for every TCP connection, and
    # its proxy-headers middleware rewrites the peer to a ``(host, port)``
    # tuple even for empty or garbage forwarded values, never to ``None``. So
    # ``None`` means some other ASGI server or middleware left the peer unset,
    # and an unattributable peer is precisely the one this allowlist must not
    # admit by accident. Operators who genuinely cannot enumerate peers have
    # the ``*`` opt-out above.
    client_host = websocket.client.host if websocket.client else None
    if "*" not in WS_ALLOWED_CLIENTS and client_host not in WS_ALLOWED_CLIENTS:
        await websocket.close(code=4003, reason="WebSocket access is restricted to allowed clients")
        return

    # Cross-site WebSocket hijacking (CWE-1385) guard. The loopback IP check
    # above is NOT sufficient: a WebSocket opened by JavaScript on any site the
    # victim visits originates from the victim's own browser, so its peer is
    # 127.0.0.1 and it passes the IP allowlist. Unlike fetch(), the browser's
    # Same-Origin Policy does not block the connection, and Starlette's
    # CORSMiddleware never sees the WebSocket ASGI scope — so without this the
    # attacker page gets full PTY control (keystroke injection = RCE, plus
    # read-back of everything the terminal renders). The browser attaches an
    # Origin header (and a Host it cannot forge) on every cross-site handshake,
    # so accept the connection only when it is same-origin with the request
    # Host — the request the bundled viewer makes, and the one an attacker page
    # cannot spoof — or when the Origin is in the explicit allowlists. In the
    # default config the same-origin match is DNS-rebinding-safe because
    # TrustedHostMiddleware validates Host against ALLOWED_HOSTS on this same
    # WebSocket scope first (CAO_ALLOWED_HOSTS="*" opts out of that; see
    # is_ws_origin_allowed).
    origin = websocket.headers.get("origin")
    if not is_ws_origin_allowed(
        origin, websocket.headers.get("host"), websocket.scope.get("scheme")
    ):
        logger.warning(
            "Rejected WebSocket attach for terminal %r: disallowed Origin %r",
            terminal_id,
            origin,
        )
        await websocket.close(code=4403, reason="WebSocket Origin not allowed")
        return

    # When the HTTP auth layer is enabled, the WS handshake must also prove
    # identity: browsers cannot set request headers on a WebSocket handshake,
    # so the token is accepted from the Authorization header or a ``?token=``
    # query parameter. The token is verified with the same JWKS/issuer/
    # audience/expiry logic as the HTTP layer and must grant ``SCOPE_WRITE``
    # or ``SCOPE_ADMIN``. ``SCOPE_READ`` is enough to watch HTTP output, not
    # to type into the PTY. Default-off (auth disabled): no token is required
    # and behavior is byte-for-byte unchanged.
    if is_auth_enabled():
        token = _extract_bearer(websocket.headers.get("authorization"))
        if not token:
            token = websocket.query_params.get("token")
        if not token:
            logger.warning(
                "Rejected WebSocket attach for terminal %r: auth enabled, missing bearer token",
                terminal_id,
            )
            await websocket.close(code=4401, reason="Unauthorized")
            return
        try:
            scopes = extract_scopes_from_token(token)
        except Exception:
            logger.warning(
                "Rejected WebSocket attach for terminal %r: auth enabled, invalid bearer token",
                terminal_id,
            )
            await websocket.close(code=4401, reason="Unauthorized")
            return
        if SCOPE_WRITE not in scopes and SCOPE_ADMIN not in scopes:
            logger.warning(
                "Rejected WebSocket attach for terminal %r: token lacks %r/%r scope",
                terminal_id,
                SCOPE_WRITE,
                SCOPE_ADMIN,
            )
            await websocket.close(code=4401, reason="Unauthorized")
            return

    # The row, and whether input to it is refused, read off the loop before
    # accept (#1074).
    metadata, input_refusal = await asyncio.to_thread(_ws_input_refusal, terminal_id)
    if (
        metadata
        and metadata.get("provider") == ProviderType.KIRO_CLI.value
        and input_refusal is not None
        and input_refusal.reason == TerminalInputBlockedReason.INIT_FAILED
        and metadata.get("deferred_init_runtime_reclaimed")
    ):
        logger.warning(
            "Rejected WebSocket attach for terminal %r: its untrusted runtime was reclaimed",
            terminal_id,
        )
        await websocket.close(code=4409, reason="Terminal runtime was reclaimed")
        return

    await websocket.accept()

    if not metadata:
        await websocket.close(code=4004, reason="Terminal not found")
        return

    # Defence-in-depth: re-validate the names from the DB before they
    # flow into a tmux subprocess argument. The POST /sessions handler
    # now validates user-supplied session_name, but pre-existing rows
    # or future code paths could still bypass that, and tmux parses
    # ':' / '.' as target delimiters. Bind the validator return values
    # so the sanitization is explicit at the actual sink below.
    # This tmux-shaped validation is deliberately applied to every backend.
    try:
        session_name = validate_tmux_name(metadata["tmux_session"], "session_name")
        window_name = validate_tmux_name(metadata["tmux_window"], "window_name")
    except ValueError:
        await websocket.close(code=4003, reason="Invalid tmux target name")
        return

    # The attach argv and, in pane spawn mode, the pane its input must select
    # come from one lookup, so they cannot disagree. A lookup that fails, or an
    # answer of the wrong shape, refuses the attach: input that could not be
    # routed to its own pane must never be delivered to whichever is active.
    try:
        attach_command, input_focus = await asyncio.to_thread(
            get_backend().prepare_web_attach_input, session_name, window_name
        )
    except TerminalBackendError as e:
        logger.error(f"Web attach failed for terminal {terminal_id}: {e}")
        await websocket.close(code=4004, reason="Failed to attach terminal")
        return
    if input_focus is not None and not (
        isinstance(input_focus, tuple)
        and len(input_focus) == 2
        and all(isinstance(part, str) and part for part in input_focus)
    ):
        logger.error(f"Web attach failed for terminal {terminal_id}: malformed input focus")
        await websocket.close(code=4004, reason="Failed to attach terminal")
        return

    input_window = _web_input_window(input_focus[0]) if input_focus is not None else None
    input_owner = object()
    escape_hold_s = _WEB_INPUT_ESCAPE_HOLD_FALLBACK_S
    if input_window is not None:
        try:
            answer = await asyncio.to_thread(get_backend().web_input_escape_hold)
        except Exception as e:  # noqa: BLE001 — the fallback is long enough for tmux defaults
            logger.warning(f"Could not read the escape delay for terminal {terminal_id}: {e}")
        else:
            if isinstance(answer, (int, float)) and not isinstance(answer, bool) and answer >= 0:
                escape_hold_s = float(answer)
    focus_failure_logged = False
    drain_timeout_logged = False

    async def _select_own_pane() -> bool:
        """Make this terminal's pane the active one; False if it can't be."""
        nonlocal focus_failure_logged
        assert input_focus is not None
        try:
            await asyncio.to_thread(get_backend().focus_web_input, input_focus[1])
        except Exception as e:  # noqa: BLE001 — never route input to a pane we could not select
            if not focus_failure_logged:
                focus_failure_logged = True
                logger.warning(
                    "Dropping WebSocket input for terminal %r: could not focus its pane (%s)",
                    terminal_id,
                    e,
                )
            return False
        return True

    async def _release_own_pane() -> None:
        """End the turn a successful ``_select_own_pane`` began."""
        assert input_focus is not None
        try:
            await asyncio.to_thread(get_backend().release_web_input, input_focus[1])
        except Exception as e:  # noqa: BLE001 — the next focus retries the release
            logger.warning(f"Could not end the input turn for terminal {terminal_id}: {e}")

    # Create PTY pair for backend attach
    master_fd, slave_fd = pty.openpty()

    # Set initial terminal size
    winsize = struct.pack("HHHH", 24, 80, 0, 0)
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)

    # Start the configured backend's interactive client inside the PTY.
    # Container/devcontainer environments often leave TERM unset or set to
    # ``dumb``, which strips colours, breaks cursor positioning and corrupts
    # the Ink-based TUIs that agent CLIs render. Force a sane default so the
    # browser-side xterm.js renderer sees the escape sequences it expects.
    # Any explicit non-dumb TERM the operator set is preserved.
    pty_env = _build_pty_env()
    proc = subprocess.Popen(
        attach_command,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
        preexec_fn=os.setsid,
        env=pty_env,
    )
    slave_path = os.ttyname(slave_fd)
    os.close(slave_fd)
    # Pane mode: the view shows the whole shared window; select this
    # terminal's pane so its cursor starts on the right agent.
    if input_window is not None:
        async with input_window.turn(input_owner):
            if await _select_own_pane():
                await _release_own_pane()

    # Make master_fd non-blocking for event-driven reads
    flag = fcntl.fcntl(master_fd, fcntl.F_GETFL)
    fcntl.fcntl(master_fd, fcntl.F_SETFL, flag | os.O_NONBLOCK)

    loop = asyncio.get_event_loop()
    output_queue: asyncio.Queue[bytes] = asyncio.Queue()
    done = asyncio.Event()

    def _on_pty_data():
        """Callback when PTY has data available."""
        try:
            data = os.read(master_fd, 65536)
            if data:
                output_queue.put_nowait(data)
            else:
                done.set()
        except BlockingIOError:
            pass
        except OSError:
            done.set()

    loop.add_reader(master_fd, _on_pty_data)

    async def _forward_output():
        """Read from PTY queue and send to WebSocket."""
        while not done.is_set():
            try:
                data = await asyncio.wait_for(output_queue.get(), timeout=1.0)
                # Drain any additional pending data for batching
                while not output_queue.empty():
                    try:
                        data += output_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                await websocket.send_bytes(data)
            except asyncio.TimeoutError:
                if proc.poll() is not None:
                    break
            except (Exception, asyncio.CancelledError):
                break

    # A terminal trusted at attach time is never re-checked; one that is not has
    # each input frame re-checked until it passes, and trust only moves one way.
    input_trusted = input_refusal is None
    input_drop_logged = False

    async def _input_allowed() -> bool:
        nonlocal input_trusted, input_drop_logged
        if input_trusted:
            return True
        try:
            row, refusal = await asyncio.to_thread(_ws_input_refusal, terminal_id)
        except Exception:  # noqa: BLE001 — an unreadable row is not a trusted one
            reason = "check_failed"
        else:
            if row and refusal is None:
                input_trusted = True
                return True
            reason = (
                refusal.reason.value
                if refusal is not None and refusal.reason is not None
                else "terminal_not_found"
            )
        if not input_drop_logged:
            input_drop_logged = True
            logger.warning(
                "Dropping WebSocket input for terminal %r until its Kiro identity is "
                + "verified (%s)",
                terminal_id,
                reason,
            )
        return False

    async def _write_input(raw: bytes) -> None:
        # Write in chunks to avoid overflowing the PTY buffer
        chunk_size = 1024
        for i in range(0, len(raw), chunk_size):
            os.write(master_fd, raw[i : i + chunk_size])
            if i + chunk_size < len(raw):
                await asyncio.sleep(0.01)

    async def _forward_input():
        """Receive from WebSocket and write to PTY."""
        nonlocal drain_timeout_logged
        try:
            while not done.is_set():
                msg = await websocket.receive_text()
                payload = json.loads(msg)
                if payload.get("type") == "input":
                    if not await _input_allowed():
                        # Dropped: zero bytes reach the PTY (#1074).
                        continue
                    raw = payload["data"].encode()
                    if input_window is None:
                        await _write_input(raw)
                        continue
                    # Pane mode: select this terminal's pane on every frame (an
                    # operator in a real terminal may have moved it), and hold
                    # the window until tmux has read the bytes, so a paste's
                    # later chunks cannot follow another terminal's selection;
                    # past that, for as long as tmux may still be holding a
                    # trailing Escape as a partial key.
                    async with input_window.turn(input_owner):
                        if not await _select_own_pane():
                            # Dropped: never deliver keys to another agent's pane.
                            continue
                        try:
                            await _write_input(raw)
                            drained = await _wait_for_pty_drain(slave_path)
                        finally:
                            await _release_own_pane()
                        input_window.after_write(input_owner, raw, escape_hold_s)
                        if not drained:
                            if not drain_timeout_logged:
                                drain_timeout_logged = True
                                logger.warning(
                                    "tmux did not read WebSocket input for terminal %r "
                                    "within %.1fs; releasing its window anyway",
                                    terminal_id,
                                    _WEB_INPUT_DRAIN_TIMEOUT_S,
                                )
                elif payload.get("type") == "resize":
                    rows = payload.get("rows", 24)
                    cols = payload.get("cols", 80)
                    winsize_data = struct.pack("HHHH", rows, cols, 0, 0)
                    fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize_data)
                    # Explicitly notify tmux of the size change —
                    # TIOCSWINSZ on the master doesn't always deliver
                    # SIGWINCH to the child process group.
                    try:
                        os.kill(proc.pid, signal.SIGWINCH)
                    except OSError:
                        pass
        except WebSocketDisconnect:
            pass
        except (Exception, asyncio.CancelledError):
            pass
        finally:
            done.set()

    try:
        await asyncio.gather(_forward_output(), _forward_input())
    except (Exception, asyncio.CancelledError):
        pass
    finally:
        done.set()
        try:
            loop.remove_reader(master_fd)
        except Exception:
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        # Terminate tmux attach (just detaches, doesn't kill the session)
        proc.terminate()
        try:
            await asyncio.wait_for(asyncio.to_thread(proc.wait), timeout=3.0)
        except asyncio.TimeoutError:
            proc.kill()
            await asyncio.to_thread(proc.wait)


# ── Flow management endpoints ────────────────────────────────────────


@app.get("/flows", response_model=List[Flow])
async def list_flows(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> List[Flow]:
    """List all flows."""
    try:
        return flow_service.list_flows()
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list flows: {str(e)}",
        )


@app.get("/flows/{name}", response_model=Flow)
async def get_flow(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Flow:
    """Get a specific flow by name."""
    try:
        return flow_service.get_flow(name)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get flow: {str(e)}",
        )


@app.post("/flows/validate")
async def validate_flow(
    body: FlowDefinitionInput,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Check a flow definition without writing anything (read scope, like workflow validate)."""
    errors = flow_service.validate_flow_definition(
        body.model_dump(), must_be_new=True, require_prompt_template=True
    )
    next_runs: List[str] = []
    if not any(e["field"] == "schedule" for e in errors):
        next_runs = [t.isoformat() for t in flow_service.next_fire_times(body.schedule, 3)]
    return {"valid": not errors, "errors": errors, "next_runs": next_runs}


@app.post("/flows", response_model=Flow, status_code=status.HTTP_201_CREATED)
async def create_flow(
    body: CreateFlowRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Flow:
    """Create a new flow.

    Answers 422 with ``detail.errors`` for a bad definition, then 409 when the name is
    taken or the target file is the file another flow is registered from; either way
    nothing is written. Otherwise it writes a .flow.md file with YAML frontmatter and
    prompt body and registers it via flow_service.add_flow(). ``enabled=false`` registers
    it disabled.
    """
    errors = flow_service.validate_flow_definition(body.model_dump(), must_be_new=False)
    if errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"errors": errors}
        )
    flows_dir = CAO_HOME_DIR / "flows"
    file_path = flows_dir / f"{body.name}.flow.md"
    conflict = flow_service.find_create_conflict(body.name, str(file_path))
    if conflict:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict)
    try:
        flows_dir.mkdir(parents=True, exist_ok=True)

        # Serialize via yaml.safe_dump so a multi-line value becomes a quoted
        # scalar rather than injecting a new frontmatter key.
        frontmatter = yaml.safe_dump(
            {
                "name": body.name,
                "schedule": body.schedule,
                "agent_profile": body.agent_profile,
                "provider": body.provider,
            },
            sort_keys=False,
        )
        file_content = "---\n" + frontmatter + "---\n" + body.prompt_template

        # A temp file and a rename, so a symlink at the target is replaced, not written through.
        unlocked_atomic_write(file_path, file_content)

        return flow_service.add_flow(str(file_path), enabled=body.enabled)
    except ValueError:
        logger.warning("Flow %r was refused at registration", body.name, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The flow could not be registered; see the server log",
        )
    except Exception:
        logger.exception("Failed to create flow %r", body.name)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create flow; see the server log",
        )


@app.put("/flows/{name}", response_model=Flow)
async def update_flow(
    name: str,
    body: UpdateFlowRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Flow:
    """Update a flow in place (schedule, profile, provider, prompt); other front-matter keys stay."""
    try:
        return flow_service.update_flow(name, body.model_dump(), CAO_HOME_DIR / "flows")
    except FlowNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except FlowDefinitionError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"errors": e.errors}
        )
    except (FlowFileOutsideHomeError, FlowFileMissingError) as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except Exception:
        logger.exception("Failed to update flow %r", name)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update flow; see the server log",
        )


@app.delete("/flows/{name}")
async def remove_flow(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_ADMIN)),
) -> Dict:
    """Remove a flow."""
    try:
        flow_service.remove_flow(name)
        return {"success": True}
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to remove flow: {str(e)}",
        )


@app.post("/flows/{name}/enable")
async def enable_flow(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Enable a flow."""
    try:
        flow_service.enable_flow(name)
        return {"success": True}
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to enable flow: {str(e)}",
        )


@app.post("/flows/{name}/disable")
async def disable_flow(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Disable a flow."""
    try:
        flow_service.disable_flow(name)
        return {"success": True}
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to disable flow: {str(e)}",
        )


@app.post("/flows/{name}/run")
async def run_flow(
    name: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Manually execute a flow."""
    try:
        executed = await flow_service.execute_flow(name)
        return {"executed": executed}
    except KiroAgentIdentityError as e:  # a refused launch; the flow exists
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to execute flow: {str(e)}",
        )


# ── Memory endpoints ─────────────────────────────────────────────────
# REST mirror of `cao memory list/show/delete/clear` (issue #286). The server
# has no meaningful cwd, so project scope is addressed by an explicit scope_id
# query param instead of terminal_context — passing a client cwd would be
# routed through resolve_project_id(), whose CAO_PROJECT_ID override applies
# unconditionally and could silently target the wrong project.


def _get_memory_service():
    """Build a MemoryService (lazy import mirrors the circular-import guard
    in memory_service._is_memory_enabled; module-level factory so tests can
    patch it like the CLI's _get_memory_service)."""
    from cli_agent_orchestrator.services.memory_service import MemoryService

    return MemoryService()


def _memory_partial_write_response(error: Any, *, include_superseded: bool = True) -> JSONResponse:
    """Preserve the typed partial-write contract across the HTTP boundary."""
    partial_write = {
        "key": error.key,
        "scope": error.scope,
        "scope_id": error.scope_id,
        "file_path": error.file_path,
        "completed_phases": error.completed_phases,
    }
    if error.repair_command:
        partial_write["repair_command"] = error.repair_command
    if include_superseded and error.superseded:
        partial_write["superseded"] = [item.model_dump(mode="json") for item in error.superseded]
    if error.reverse_undo is not None:
        partial_write["reverse_undo"] = error.reverse_undo
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "error_kind": error.error_kind,
            "partial_write": partial_write,
        },
    )


class InternalMemoryContext(BaseModel):
    terminal_id: Optional[str] = None
    session_name: Optional[str] = None
    provider: Optional[str] = None
    agent_profile: Optional[str] = None
    cwd: Optional[str] = None


class InternalMemoryStoreRequest(BaseModel):
    content: str
    scope: MemoryScope = MemoryScope.PROJECT
    memory_type: MemoryType = MemoryType.PROJECT
    # Lenient, not strict: these routes back the MCP memory tools, which have
    # always let MemoryService._sanitize_key normalize the key. Strict validation
    # here 422'd calls that succeed in-process, so enabling CAO_MEMORY_API_URL
    # broke working callers. See LenientMemoryKey.
    # Lenient, not strict: these routes back the MCP memory tools, which have
    # always let MemoryService._sanitize_key normalize the key. Strict validation
    # here 422'd calls that succeed in-process, so enabling CAO_MEMORY_API_URL
    # broke working callers. See LenientMemoryKey.
    key: Optional[LenientMemoryKey] = None
    tags: str = ""
    kind: Optional[Literal["fact", "ruling", "state"]] = None
    terminal_context: Optional[InternalMemoryContext] = None


class InternalMemoryRecallRequest(BaseModel):
    query: Optional[str] = None
    scope: Optional[MemoryScope] = None
    memory_type: Optional[MemoryType] = None
    limit: int = Field(default=10, ge=1, le=100)
    terminal_context: Optional[InternalMemoryContext] = None
    search_mode: Optional[str] = None
    sort_by: Optional[str] = None
    include_related: bool = False
    record_access: bool = True
    detail: Literal["full", "snippet"] = "full"
    include_v2_fields: Optional[bool] = None


class InternalMemoryGetRequest(BaseModel):
    key: LenientMemoryKey
    scope: Optional[MemoryScope] = None
    include_history: bool = False
    max_chars: int = Field(default=8000, ge=1, le=100_000)
    record_access: bool = True
    terminal_context: Optional[InternalMemoryContext] = None


class InternalMemoryRestoreRequest(BaseModel):
    key: LenientMemoryKey  # see InternalMemoryStoreRequest.key
    scope: MemoryScope = MemoryScope.PROJECT
    version: Optional[str] = Field(default=None, max_length=256)
    terminal_context: Optional[InternalMemoryContext] = None


class InternalMemoryRelatedRequest(BaseModel):
    key: str
    scope: Optional[str] = None
    depth: int = Field(default=1, ge=1)
    types: Optional[List[str]] = None
    direction: str = "both"
    limit: int = Field(default=20, ge=1, le=100)
    terminal_context: Optional[InternalMemoryContext] = None


class InternalMemoryMapRequest(BaseModel):
    scope: Optional[str] = None
    entity_id: Optional[str] = None
    kind: Optional[str] = None
    limit: int = Field(default=20, ge=1, le=100)
    terminal_context: Optional[InternalMemoryContext] = None


class InternalMemoryForgetRequest(BaseModel):
    key: LenientMemoryKey  # see InternalMemoryStoreRequest.key
    scope: MemoryScope = MemoryScope.PROJECT
    terminal_context: Optional[InternalMemoryContext] = None


class InternalMemoryInjectionRequest(BaseModel):
    terminal_context: InternalMemoryContext
    budget_chars: int = Field(default=3000, ge=0, le=20000)
    mode: str = Field(default="v1", pattern="^(v1|v2)$")
    task_description: str = Field(default="", max_length=1000)
    include_session_scope: bool = True


@app.post("/internal/memory/store")
async def internal_memory_store(
    body: InternalMemoryStoreRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Any:
    """Store memory on this node for a remote CAO worker."""
    from cli_agent_orchestrator.services.memory_service import MemoryPartialWriteError
    from cli_agent_orchestrator.services.memory_similar import find_similar

    _require_memory_enabled()
    service = _get_memory_service()
    terminal_context = (
        body.terminal_context.model_dump(exclude_none=True) if body.terminal_context else None
    )
    try:
        memory = await service.store(
            content=body.content,
            scope=body.scope.value,
            memory_type=body.memory_type.value,
            key=body.key,
            tags=body.tags,
            kind=body.kind,
            receipt_source_verified=False,
            terminal_context=terminal_context,
        )
    except MemoryPartialWriteError as error:
        return _memory_partial_write_response(error)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    result: Dict[str, Any] = {
        "memory": memory.model_dump(mode="json"),
        "action": memory.action,
    }
    if memory.superseded:
        result["superseded"] = [item.model_dump(mode="json") for item in memory.superseded]
    similar = await find_similar(service, memory, terminal_context)
    if similar:
        result["similar"] = [item.model_dump(mode="json") for item in similar]
    return result


@app.post("/internal/memory/recall")
async def internal_memory_recall(
    body: InternalMemoryRecallRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict[str, Any]:
    """Recall memory using context resolved by a remote worker node."""
    _require_memory_enabled()
    from cli_agent_orchestrator.services.memory_gateway import record_served
    from cli_agent_orchestrator.services.settings_service import (
        is_memory_recall_v2_fields_enabled,
    )

    include_v2_fields = (
        is_memory_recall_v2_fields_enabled()
        if body.include_v2_fields is None
        else body.include_v2_fields
    )
    service = _get_memory_service()
    terminal_context = (
        body.terminal_context.model_dump(exclude_none=True) if body.terminal_context else None
    )
    memories = await service.recall(
        query=body.query,
        scope=body.scope.value if body.scope else None,
        memory_type=body.memory_type.value if body.memory_type else None,
        limit=body.limit,
        terminal_context=terminal_context,
        search_mode=body.search_mode,
        sort_by=body.sort_by,
        include_related=body.include_related,
        record_access=body.record_access,
        detail=body.detail,
        include_v2_fields=include_v2_fields,
    )

    # One serializer for both recall surfaces (this route and the MCP
    # memory_recall tool); see models/memory.py.
    reply = {
        "memories": [
            recall_wire_dict(
                memory,
                detail=body.detail,
                include_v2_fields=include_v2_fields,
            )
            for memory in memories
        ]
    }
    if body.record_access:
        # The terminal id is the caller's claim, so the receipt is marked remote.
        await record_served(
            service,
            memories,
            reply,
            terminal_context,
            origin="remote",
            query=body.query,
            mode=body.search_mode,
            detail=body.detail,
        )
    return reply


@app.post("/internal/memory/get")
async def internal_memory_get(
    body: InternalMemoryGetRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Any:
    """Read one exact memory for a remote CAO worker."""
    from cli_agent_orchestrator.services.memory_gateway import opened_note_sink, record_opened
    from cli_agent_orchestrator.services.memory_service import (
        MemoryAmbiguousScopeError,
        MemoryDisabledError,
        MemoryNotFoundError,
    )

    _require_memory_enabled()
    service = _get_memory_service()
    terminal_context = (
        body.terminal_context.model_dump(exclude_none=True) if body.terminal_context else None
    )
    # A non-accessing read is an inspection, not an agent opening a note.
    opened = opened_note_sink() if body.record_access else None
    try:
        memory = await service.get_memory(
            key=body.key,
            scope=body.scope.value if body.scope else None,
            include_history=body.include_history,
            max_chars=body.max_chars,
            record_access=body.record_access,
            terminal_context=terminal_context,
            **({} if opened is None else {"opened": opened}),
        )
    except MemoryAmbiguousScopeError as error:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "error_kind": error.error_kind,
                "error": f"memory key {error.key!r} exists in scopes: {', '.join(error.scopes)}",
                "key": error.key,
                "scopes": error.scopes,
            },
        )
    except MemoryNotFoundError as error:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={
                "error_kind": error.error_kind,
                "error": f"memory not found: {error.key!r}",
                "key": error.key,
            },
        )
    except MemoryDisabledError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Memory system is disabled"
        )
    reply = {"memory": memory}
    if opened is not None:
        # The terminal id is the caller's claim, so the receipt is marked remote.
        await record_opened(service, opened, reply, terminal_context, origin="remote")
    return reply


@app.post("/internal/memory/related")
async def internal_memory_related(
    body: InternalMemoryRelatedRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Any:
    """Return relationship neighbours using context resolved by a remote worker."""
    from cli_agent_orchestrator.services.memory_service import InvalidRelatedArgument

    _require_memory_enabled()
    try:
        result = cast(
            Dict[str, Any],
            await _get_memory_service().related(
                body.key,
                scope=body.scope,
                depth=body.depth,
                types=body.types,
                direction=body.direction,
                limit=body.limit,
                terminal_context=(
                    body.terminal_context.model_dump(exclude_none=True)
                    if body.terminal_context
                    else None
                ),
            ),
        )
    except InvalidRelatedArgument as exc:
        # A fixed literal per cause: the caller's value is never echoed back.
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error_kind": "invalid_argument",
                "error": InvalidRelatedArgument.MESSAGES[exc.code],
            },
        )
    except ValueError:
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error_kind": "invalid_argument",
                "error": "invalid related-memory argument",
            },
        )
    if result.get("error_kind") == "not_found":
        return JSONResponse(status_code=404, content=result)
    if result.get("error_kind") == "ambiguous_scope":
        return JSONResponse(status_code=409, content=result)
    return result


@app.post("/internal/memory/map")
async def internal_memory_map(
    body: InternalMemoryMapRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Any:
    _require_memory_enabled()
    try:
        return await _get_memory_service().entity_map(
            scope=body.scope,
            entity_id=body.entity_id,
            kind=body.kind,
            limit=body.limit,
            terminal_context=(
                body.terminal_context.model_dump(exclude_none=True)
                if body.terminal_context
                else None
            ),
        )
    except ValueError:
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error_kind": "invalid_argument",
                "error": "invalid memory map argument",
            },
        )


@app.post("/internal/memory/restore")
async def internal_memory_restore(
    body: InternalMemoryRestoreRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Any:
    """Undo an automatic supersede for a remote CAO worker (#1335)."""
    _require_memory_enabled()
    from cli_agent_orchestrator.services.memory_service import MemoryPartialWriteError

    try:
        return cast(
            Dict[str, Any],
            await _get_memory_service().restore(
                body.key,
                scope=body.scope.value,
                version=body.version,
                terminal_context=(
                    body.terminal_context.model_dump(exclude_none=True)
                    if body.terminal_context
                    else None
                ),
                receipt_source_verified=False,
            ),
        )
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except MemoryPartialWriteError as error:
        return _memory_partial_write_response(error)


@app.post("/internal/memory/forget")
async def internal_memory_forget(
    body: InternalMemoryForgetRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict[str, Any]:
    """Forget memory using context resolved by a remote worker node."""
    _require_memory_enabled()
    try:
        deleted = await _get_memory_service().forget(
            key=body.key,
            scope=body.scope.value,
            terminal_context=(
                body.terminal_context.model_dump(exclude_none=True)
                if body.terminal_context
                else None
            ),
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"deleted": deleted}


@app.post("/internal/memory/context")
async def internal_memory_context(
    body: InternalMemoryInjectionRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict[str, str]:
    """Build the startup memory block for a terminal owned by another node."""
    _require_memory_enabled()
    service = _get_memory_service()
    terminal_context = body.terminal_context.model_dump(exclude_none=True)
    if body.mode == "v2":
        context = service.get_memory_context_v2(terminal_context, body.task_description)
    else:
        context = service.get_memory_context(
            terminal_context,
            budget_chars=body.budget_chars,
            include_session_scope=body.include_session_scope,
            include_agent_scope=body.include_session_scope,
        )
    return {"context": context}


def _require_memory_enabled() -> None:
    """Raise 404 when the memory subsystem is disabled.

    recall() silently returns [] when disabled, so the gate must be explicit
    rather than inferred from empty results.
    """
    from cli_agent_orchestrator.services.settings_service import is_memory_enabled

    if not is_memory_enabled():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Memory system is disabled"
        )


def _memory_scope_id(mem, base_dir: Path) -> Optional[str]:
    """Resolve the response scope_id for a recalled memory.

    session/agent results carry scope_id natively; project membership is only
    recoverable from the storage path (base_dir/<project_id>/wiki/project/...);
    global has none.
    """
    if mem.scope_id:
        return str(mem.scope_id)
    if mem.scope != MemoryScope.PROJECT.value:
        return None
    try:
        relative = Path(mem.file_path).resolve().relative_to(base_dir.resolve())
        return relative.parts[0]
    except (ValueError, IndexError):
        return None


def _memory_matches_scope_id(mem, scope_id: str, base_dir: Path) -> bool:
    """True when a recalled memory belongs to the given scope_id.

    Global memories have no scope_id (resolved as None), so they never match —
    scope_id strictly narrows to one project/session/agent.
    """
    return _memory_scope_id(mem, base_dir) == scope_id


def _to_memory_summary(mem, base_dir: Path) -> MemorySummary:
    return MemorySummary(
        key=mem.key,
        scope=mem.scope,
        scope_id=_memory_scope_id(mem, base_dir),
        memory_type=mem.memory_type,
        tags=mem.tags,
        created_at=mem.created_at,
        updated_at=mem.updated_at,
        source_kind=getattr(mem, "source_kind", "native"),
        source_path=getattr(mem, "source_path", None),
        indexed_at=getattr(mem, "indexed_at", None),
        index_freshness=getattr(mem, "index_freshness", None),
        content_truncated=bool(getattr(mem, "content_truncated", False)),
    )


@app.get("/memory/vault/status")
async def vault_status_endpoint(
    vault_id: Optional[str] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Return the existing read-only, content-free vault status projection."""
    from cli_agent_orchestrator.services.settings_service import get_vault_config
    from cli_agent_orchestrator.services.vault.binding import VaultConfigUnavailableError
    from cli_agent_orchestrator.services.vault.status import get_vault_status

    try:
        config = get_vault_config()
    except (VaultConfigUnavailableError, ValueError):
        return {"configured": False, "vaults": []}
    if not config.enabled:
        return {"configured": False, "vaults": []}

    return {
        "configured": True,
        "vaults": [
            {
                "vault_id": item.vault_id,
                "status_counts": dict(item.status_counts),
                "finding_counts": dict(item.finding_counts),
                "warnings": list(item.warnings),
                "recall_counters": dict(item.recall_counters),
                "process_local_unmapped_project_writes": item.process_local_unmapped_project_writes,
                "process_local_unmapped_project_identities": item.process_local_unmapped_project_identities,
                "process_local_non_writable_write_refusals": item.process_local_non_writable_write_refusals,
                "process_local_secret_gate_write_refusals": item.process_local_secret_gate_write_refusals,
                "secret_acceptances": dict(item.secret_acceptances),
            }
            for item in get_vault_status(config, vault_id=vault_id)
        ],
    }


@app.get("/memory", response_model=List[MemorySummary])
async def list_memories_endpoint(
    scope: Optional[MemoryScope] = None,
    memory_type: Optional[MemoryType] = Query(default=None, alias="type"),
    scope_id: Optional[MemoryScopeId] = None,
    limit: int = Query(default=50, ge=1, le=100),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> List[MemorySummary]:
    """List stored memories across all projects (mirrors `cao memory list --all`)."""
    from cli_agent_orchestrator.services.settings_service import is_non_accessing_inspection_enabled

    _require_memory_enabled()
    svc = _get_memory_service()
    try:
        # Internal limit 1000: recall truncates BEFORE the scope_id filter
        # below, so filtering a small page could return an under-filled result.
        # metadata mode: no query to rank, and it avoids the BM25 path.
        memories = await svc.recall(
            scope=scope.value if scope else None,
            memory_type=memory_type.value if memory_type else None,
            limit=1000,
            scan_all=True,
            search_mode="metadata",
            record_access=not is_non_accessing_inspection_enabled(),
        )
        if scope_id is not None:
            memories = [m for m in memories if _memory_matches_scope_id(m, scope_id, svc.base_dir)]
        return [_to_memory_summary(m, svc.base_dir) for m in memories[:limit]]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list memories: {str(e)}",
        )


@app.get("/memory/export")
async def export_memories_endpoint(
    scope: MemoryScope,
    format: str = Query(default="okf"),
    scope_id: Optional[MemoryScopeId] = None,
    include_history: bool = False,
    redact: bool = False,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
):
    """Stream one scope as an archive tarball (#345 D6, read-only mirror).

    Declared BEFORE /memory/{key} so "export" is not captured as a key.
    Private scopes (session/agent) are refused outright — there is no
    include-private escape hatch over HTTP (D5). The bundle is built by
    the same directory writer into a temp dir, tar'd, and streamed.
    """
    from fastapi.responses import FileResponse
    from starlette.background import BackgroundTask

    _require_memory_enabled()
    # Private-scope gate: the CLI's --include-private is a local-operator
    # affordance; the API surface never exports private tiers.
    if scope in (MemoryScope.SESSION, MemoryScope.AGENT):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"scope '{scope.value}' is private and cannot be exported via the API",
        )
    if scope == MemoryScope.PROJECT and scope_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="scope 'project' requires scope_id",
        )

    import tempfile

    from cli_agent_orchestrator.services.memory_archive import get_backend
    from cli_agent_orchestrator.services.memory_archive.okf import export_bundle_to_tar

    svc = _get_memory_service()
    try:
        backend = get_backend(format)(svc)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    tmp_dir = tempfile.mkdtemp(prefix="cao-memory-export-")
    tar_path = Path(tmp_dir) / f"cao-memory-{scope.value}.tar.gz"

    def _cleanup() -> None:
        import shutil

        shutil.rmtree(tmp_dir, ignore_errors=True)

    try:
        export_bundle_to_tar(
            backend,
            scope.value,
            scope_id,
            tar_path,
            include_history=include_history,
            redact=redact,
        )
    except ValueError as e:
        _cleanup()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        _cleanup()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to export memories: {str(e)}",
        )

    return FileResponse(
        path=str(tar_path),
        media_type="application/gzip",
        filename=tar_path.name,
        background=BackgroundTask(_cleanup),
    )


# --------------------------------------------------------------------------- #
# Memory relationship routes (issue #511).
#
# Registered BEFORE the single-segment ``/memory/{key}`` catch-all below so the
# literal ``/memory/relationships`` collection is not captured as a key (FR-5.2;
# same precedent as ``/memory/export`` above). A route-resolution test guards
# this ordering. All go through the single MemoryRelationshipService; the route
# layer is a thin adapter that maps ValueError -> 400 and not-found -> 404 and
# never issues SQL. Responses are content-free RelationshipDTOs (NFR-1.7).
# --------------------------------------------------------------------------- #


class RelationshipCreateRequest(BaseModel):
    scope: str
    scope_id: Optional[str] = None
    source_key: str
    target_key: str
    type: str = Field(description="relates_to, contradiction, supersedes, derived_from, or part_of")
    origin: str = Field(
        description="compiler, content_link, wiki_lint, human, legacy_related_keys, external_import, vault, or dream"
    )
    status: str = "active"
    confidence: Optional[float] = None
    rank: Optional[int] = None
    attributes: Optional[Dict[str, Any]] = None


class RelationshipPatchRequest(BaseModel):
    status: Optional[str] = None
    confidence: Optional[float] = None
    rank: Optional[int] = None
    attributes: Optional[Dict[str, Any]] = None


def _relationship_service():
    from cli_agent_orchestrator.services.memory_relationship_service import (
        MemoryRelationshipService,
    )

    return MemoryRelationshipService()


@app.get("/memory/relationships")
async def list_relationships_endpoint(
    scope: str,
    scope_id: Optional[str] = None,
    source_key: Optional[str] = None,
    status_filter: Optional[str] = Query(default=None, alias="status"),
    stale: bool = False,
    limit: int = Query(default=50, ge=1, le=100),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
):
    """List relationships (read scope). Default returns ACTIVE only; ``status``
    widens; ``stale=true`` filters to stale edges. Each row is a content-free
    RelationshipDTO exposing provenance/status/timestamps (FR-5.4, AC-7).

    ``limit`` bounds the response, matching ``GET /memory``'s precedent
    (default 50, max 100). This route previously returned every row in the
    scope, so a large scope could emit an unbounded payload where every sibling
    memory list route was already capped (human review, PR #524)."""
    _require_memory_enabled()
    svc = _relationship_service()
    dtos = svc.list_relationships(
        scope,
        scope_id,
        source_key,
        status=status_filter,
        stale_only=stale,
        include_non_active=status_filter is not None,
    )
    return [d.to_dict() for d in dtos[:limit]]


@app.post("/memory/relationships")
async def create_relationship_endpoint(
    body: RelationshipCreateRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
):
    """Create/upsert a relationship (write scope). Fail-closed: the service
    rejects invalid type/status/confidence/attributes, self-links, and
    cross-scope/dangling endpoints with ValueError -> 400, before persistence."""
    _require_memory_enabled()
    svc = _relationship_service()
    try:
        dto = svc.create(
            body.scope,
            body.scope_id,
            body.source_key,
            body.target_key,
            body.type,
            body.origin,
            status=body.status,
            confidence=body.confidence,
            rank=body.rank,
            attributes=body.attributes,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return dto.to_dict()


@app.patch("/memory/relationships/{relationship_id}")
async def patch_relationship_endpoint(
    relationship_id: str,
    body: RelationshipPatchRequest,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
):
    _require_memory_enabled()
    svc = _relationship_service()
    try:
        dto = svc.patch(
            relationship_id,
            status=body.status,
            confidence=body.confidence,
            rank=body.rank,
            attributes=body.attributes,
        )
    except ValueError as e:
        # not-found is raised as ValueError by the service; map to 404, other
        # validation errors to 400.
        detail = str(e)
        code = status.HTTP_404_NOT_FOUND if "not found" in detail else status.HTTP_400_BAD_REQUEST
        raise HTTPException(status_code=code, detail=detail)
    return dto.to_dict()


@app.post("/memory/relationships/{relationship_id}/promote")
async def promote_relationship_endpoint(
    relationship_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
):
    _require_memory_enabled()
    svc = _relationship_service()
    try:
        dto = svc.promote(relationship_id)
    except ValueError as e:
        detail = str(e)
        code = status.HTTP_404_NOT_FOUND if "not found" in detail else status.HTTP_400_BAD_REQUEST
        raise HTTPException(status_code=code, detail=detail)
    return dto.to_dict()


@app.post("/memory/relationships/{relationship_id}/reject")
async def reject_relationship_endpoint(
    relationship_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
):
    _require_memory_enabled()
    svc = _relationship_service()
    try:
        dto = svc.reject(relationship_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    return dto.to_dict()


@app.delete("/memory/relationships/{relationship_id}")
async def delete_relationship_endpoint(
    relationship_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
):
    """Soft-delete (write scope): status -> deleted, row retained (auditable).

    WRITE, not ADMIN, is DELIBERATE (human review, PR #524). The ADMIN-gated
    memory routes destroy user content irreversibly (a memory's file and its
    metadata row); this one only transitions a derived annotation's status and
    retains the row, so it is recoverable and forensically intact — the same
    authority already needed to CREATE the edge via POST, and no more. Gating it
    ADMIN would also make ordinary curation (rejecting a bad compiler edge)
    require an admin token while writing one did not, which is the wrong
    asymmetry. Note this is the SOFT delete; the hard purge is not exposed over
    HTTP at all — it is driven internally by ``forget()``."""
    _require_memory_enabled()
    svc = _relationship_service()
    try:
        dto = svc.soft_delete(relationship_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    return dto.to_dict()


@app.get("/memory/{key}", response_model=MemoryDetail)
async def get_memory_endpoint(
    key: MemoryKey,
    scope: Optional[MemoryScope] = None,
    scope_id: Optional[MemoryScopeId] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> MemoryDetail:
    """Show a memory by key (mirrors `cao memory show`; first match wins)."""
    from cli_agent_orchestrator.services.settings_service import is_non_accessing_inspection_enabled

    _require_memory_enabled()
    svc = _get_memory_service()
    try:
        memory = await svc.read_exact_key(
            key,
            scope=scope.value if scope else None,
            scope_id=scope_id,
            scan_all=True,
            record_access=not is_non_accessing_inspection_enabled(),
        )
        if memory is not None:
            return MemoryDetail(
                content=memory.content,
                **_to_memory_summary(memory, svc.base_dir).model_dump(),
            )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Memory '{key}' not found"
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get memory: {str(e)}",
        )


@app.delete("/memory/{key}")
async def delete_memory_endpoint(
    key: MemoryKey,
    scope: MemoryScope = MemoryScope.PROJECT,
    scope_id: Optional[MemoryScopeId] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_ADMIN)),
) -> Dict:
    """Delete a memory by key (mirrors `cao memory delete`).

    Unlike the MCP memory_forget tool (which resolves context from
    CAO_TERMINAL_ID), non-global scopes require an explicit scope_id.
    """
    from cli_agent_orchestrator.services.memory_service import MemoryDisabledError

    _require_memory_enabled()
    if scope != MemoryScope.GLOBAL and scope_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"scope '{scope.value}' requires scope_id",
        )
    svc = _get_memory_service()
    try:
        deleted = await svc.forget(key=key, scope=scope.value, scope_id=scope_id)
    except MemoryDisabledError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Memory system is disabled"
        )
    except ValueError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from error
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete memory: {str(e)}",
        )
    if deleted.action == "absent":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Memory '{key}' not found in scope '{scope.value}'",
        )
    return {
        "success": True,
        "action": deleted.action,
        "path": deleted.path,
        "source_kind": deleted.source_kind,
    }


@app.delete("/memory")
async def clear_memories_endpoint(
    scope: MemoryScope,
    scope_id: Optional[MemoryScopeId] = None,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_ADMIN)),
) -> Dict:
    """Clear all memories in a scope (mirrors `cao memory clear`).

    Best-effort per-item loop (warn-and-continue), reporting deleted_count —
    deliberately not all-or-nothing.
    """
    from cli_agent_orchestrator.services.memory_service import MemoryDisabledError

    _require_memory_enabled()
    if scope != MemoryScope.GLOBAL and scope_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"scope '{scope.value}' requires scope_id",
        )
    svc = _get_memory_service()
    try:
        memories = await svc.recall(
            scope=scope.value, limit=1000, scan_all=True, search_mode="metadata"
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to clear memories: {str(e)}",
        )
    if scope_id is not None:
        memories = [m for m in memories if _memory_matches_scope_id(m, scope_id, svc.base_dir)]

    deleted_count = 0
    for mem in memories:
        try:
            # session/agent results carry scope_id natively; project results
            # need the query param (their recalled scope_id is None).
            result = await svc.forget(
                key=mem.key,
                scope=scope.value,
                scope_id=mem.scope_id or scope_id,
            )
            if result.action in {"deleted", "deindexed", "deleted_and_deindexed"}:
                deleted_count += 1
        except MemoryDisabledError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Memory system is disabled"
            )
        except Exception as e:
            logger.warning("Failed to delete memory %r during clear: %s", mem.key, e)
    return {"success": True, "deleted_count": deleted_count}


# =============================================================================
# Workflow outcome endpoints (self-learning Phase 1)
# =============================================================================


class OutcomeCreateBody(BaseModel):
    session_name: str
    task_label: str
    success: bool
    workflow_name: Optional[str] = None
    agent_profile: Optional[str] = None
    source_terminal_id: Optional[str] = None
    score: Optional[int] = None
    friction_notes: str = ""
    # Issue #1082: joins this outcome to one launch record. The route checks
    # the binding against the stored record (see create_outcome_endpoint).
    launch_terminal_id: Optional[str] = None


def _require_learning_enabled() -> None:
    """Raise 404 when workflow self-learning is disabled, 503 when unknown.

    list_outcomes() silently returns [] when disabled, so the gate must be
    explicit rather than inferred from empty results (same reasoning as
    ``_require_memory_enabled``).

    The 404/503 split is the point: an unreadable settings.json resolves to
    "disabled" internally (learning fails closed, by design), but reporting THAT
    as 404 tells the caller a configuration story about a filesystem fault. 503
    says "I cannot tell", which is what an operator needs to hear.

    ``_require_memory_enabled`` deliberately has no 503 branch — memory fails
    OPEN, so an unreadable file there resolves to enabled and cannot mislead.
    """
    from cli_agent_orchestrator.services.outcome_service import LEARNING_DISABLED_MESSAGE
    from cli_agent_orchestrator.services.settings_service import (
        is_learning_enabled,
        learning_status,
    )

    if is_learning_enabled():
        return
    # Disabled — but WHY? learning_status() is consulted only to explain the
    # False, never to decide it, so is_learning_enabled() remains the single
    # decision point every override and test seam already targets.
    st = learning_status()
    if st.unreadable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=st.detail)
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=LEARNING_DISABLED_MESSAGE)


@app.post("/outcomes")
async def create_outcome_endpoint(
    body: OutcomeCreateBody,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Record a workflow outcome (self-learning signal)."""
    from cli_agent_orchestrator.services.outcome_service import (
        LEARNING_DISABLED_MESSAGE,
        LearningDisabledError,
        OutcomeService,
    )

    _require_learning_enabled()
    link_record_id = _bound_launch_record_id(body)
    try:
        outcome = OutcomeService().record_outcome(
            session_name=body.session_name,
            task_label=body.task_label,
            success=body.success,
            workflow_name=body.workflow_name,
            agent_profile=body.agent_profile,
            source_terminal_id=body.source_terminal_id,
            score=body.score,
            friction_notes=body.friction_notes,
        )
    except LearningDisabledError:
        # LEARNING_DISABLED_MESSAGE, not a hand-written string: it carries
        # LEARNING_DISABLED_CODE, which is what the MCP layer matches on before
        # reporting `disabled: true`. This is the race path — learning was enabled
        # when _require_learning_enabled() ran and disabled by the time the write
        # landed — so it is genuinely the feature gate and must read as such.
        # A bare detail here would surface as a plain error instead, making the
        # discriminator's coverage depend on which of two gates fired.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=LEARNING_DISABLED_MESSAGE)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not body.launch_terminal_id:
        return {"success": True, "outcome": outcome}
    launch_linked = False
    if link_record_id is not None:
        # Best-effort join: never turns a recorded outcome into a failed
        # response. ``link_launch_outcome`` already swallows its own
        # exceptions; this try/except is defense in depth so a bad value can
        # never surface as a 500 on an outcome already committed above.
        try:
            from cli_agent_orchestrator.clients.database import link_launch_outcome

            launch_linked = link_launch_outcome(
                link_record_id, body.success, cast(str, body.source_terminal_id)
            )
        except Exception as e:
            logger.warning(f"Launch outcome link failed for {body.launch_terminal_id}: {e}")
    return {"success": True, "outcome": outcome, "launch_linked": launch_linked}


def _bound_launch_record_id(body: OutcomeCreateBody) -> Optional[int]:
    """Authorise an outcome's launch link from the stored launch record (issue #1082).

    Runs before the outcome is written, so a refusal writes nothing. The
    stored record, which outlives teardown, is the authority, not the live
    terminal row: a link is allowed only for a self-report or from the
    launch's direct creator (its recorded ``caller_id``). The MCP tool's own
    pre-check only stops live outsiders early.

    - Records exist for the id but none is bound to the reporter: 403.
    - ``launch_terminal_id`` without ``source_terminal_id``: 403 (fail closed).
    - No record for the id (a remote worker's record lives on its own node, a
      best-effort write failed, or it predates this table), or the binding
      read raises: returns None, so the outcome is written but not linked.

    Same trust class as #912: ``source_terminal_id`` is asserted by the
    client and this API authorises by scope only, so this stops a confused or
    prompt-injected agent working through the tool, not a direct HTTP caller
    holding ``cao:write``.
    """
    if not body.launch_terminal_id:
        return None
    if not body.source_terminal_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Refusing to link an outcome to launch {body.launch_terminal_id}: "
                "no source_terminal_id names the reporter."
            ),
        )
    try:
        from cli_agent_orchestrator.clients.database import find_bound_launch_record

        record_id, any_records = find_bound_launch_record(
            body.launch_terminal_id, body.source_terminal_id
        )
    except Exception as e:
        logger.warning(f"Launch outcome binding read failed for {body.launch_terminal_id}: {e}")
        return None
    if record_id is None and any_records:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Terminal {body.source_terminal_id} may not report an outcome for launch "
                f"{body.launch_terminal_id}: only that terminal itself or the terminal that "
                "created it may; refusing."
            ),
        )
    return record_id


class LessonCreateBody(BaseModel):
    """A retrospective lesson destined for a NAMED profile's agent scope.

    Unlike ``/internal/memory/store`` this route takes no ``terminal_context``:
    the target scope is an argument (``target_agent_profile``), and the
    caller's PROFILE is resolved here from its terminal record rather than
    accepted as a tool argument, so a caller cannot simply name the profile it
    wants to authorize as. ``source_terminal_id`` itself is still
    client-chosen, same as ``POST /outcomes`` — this route does not bind the
    caller to a request-authenticated principal, it only stops the capability
    list from coming from the agent process.
    """

    target_agent_profile: str
    content: str
    # Lenient for the same reason as InternalMemoryStoreRequest.key: the MCP
    # tool has always let MemoryService._sanitize_key normalize the key, and a
    # strict reject here would 422 calls that used to succeed in-process.
    key: Optional[LenientMemoryKey] = None
    tags: str = ""
    source_terminal_id: Optional[str] = None


@app.post("/lessons")
async def create_lesson_endpoint(
    body: LessonCreateBody,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> Any:
    """Write a retrospective lesson into a named agent profile's scope.

    The write path for ``store_lesson``, which used to instantiate
    ``MemoryService()`` in the AGENT's process — so it failed outright for any
    agent that does not share a filesystem with cao-server, and it decided the
    learning gate locally, where an unreadable ``settings.json`` resolves to
    "disabled" and ``skills/cao-learning`` tells agents to skip a ``disabled``
    payload SILENTLY. Both gates now live here: ``_require_learning_enabled``
    answers 404 (opted out, carrying ``LEARNING_DISABLED_CODE``) or 503
    (settings unreadable), which the tool translates without inventing a
    configuration story for a filesystem fault.

    Cross-agent writes stay privileged: permanent ``feedback`` memory injected
    into another agent's future sessions. The caller's profile is read from its
    terminal record and must declare the ``store_lesson`` capability. Writing
    to the caller's OWN scope needs no capability — that grants nothing beyond
    ``memory_store(scope="agent")``.
    """
    from cli_agent_orchestrator.services.memory_service import (
        MemoryDisabledError,
        MemoryPartialWriteError,
    )
    from cli_agent_orchestrator.services.outcome_service import LEARNING_DISABLED_MESSAGE
    from cli_agent_orchestrator.utils.agent_profiles import profile_declares_capability

    # No separate _require_memory_enabled(): learning_status() already ANDs
    # memory.enabled, so a disabled memory subsystem answers here with the
    # learning gate's own discriminator rather than a bare "Memory system is
    # disabled" 404 the tool could not tell from a missing route.
    _require_learning_enabled()

    target = (body.target_agent_profile or "").strip()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="target_agent_profile is required"
        )

    # Fail closed: a resolved caller identity is REQUIRED. Accepting an
    # anonymous caller would let anything with a write scope put permanent
    # feedback into any profile's scope.
    if not body.source_terminal_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="source_terminal_id is required to authorize a lesson write",
        )
    record = await asyncio.to_thread(get_terminal_metadata, body.source_terminal_id)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"calling terminal {body.source_terminal_id!r} is not registered",
        )
    caller_profile = record.get("agent_profile")

    if target != caller_profile:
        try:
            authorized = profile_declares_capability(caller_profile, "store_lesson")
        except RuntimeError as e:
            # A fault reading the profile STORE, not a known "no" — the same
            # distinction _require_learning_enabled draws for settings.json.
            # Answering 403 here would be this issue's own bug: a filesystem
            # fault reported as a confident policy decision.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"could not read profile {caller_profile!r} to authorize the write: {e}",
            )
        if not authorized:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"caller profile {caller_profile!r} is not authorized to store lessons "
                    f"for {target!r}: cross-agent lesson writes require the 'store_lesson' "
                    "capability in the caller's profile frontmatter"
                ),
            )

    # agent_profile is the TARGET so resolve_scope_id lands the lesson in the
    # worker's scope; the provenance fields still identify the actual caller.
    lesson_context = {
        "terminal_id": record["id"],
        "session_name": record.get("tmux_session"),
        "provider": record.get("provider"),
        "agent_profile": target,
    }
    service = _get_memory_service()
    try:
        memory = await service.store(
            content=body.content,
            scope=MemoryScope.AGENT.value,
            memory_type=MemoryType.FEEDBACK.value,
            key=body.key,
            tags=body.tags,
            terminal_context=lesson_context,
            receipt_source_verified=False,
        )
    except MemoryPartialWriteError as error:
        return _memory_partial_write_response(error, include_superseded=False)
    except MemoryDisabledError:
        # Race: the gate passed and memory was switched off before the write
        # landed. LEARNING_DISABLED_MESSAGE rather than the memory message so
        # the discriminator the tool matches on does not depend on which of the
        # two gates fired (same reasoning as POST /outcomes).
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=LEARNING_DISABLED_MESSAGE)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    result = {
        "success": True,
        "key": memory.key,
        "scope": memory.scope,
        "scope_id": memory.scope_id,
        "target_agent_profile": target,
    }
    if body.key is not None and service._key_was_truncated(body.key):
        result["key_truncated"] = True
        result["requested_key"] = body.key
    return result


@app.get("/outcomes")
async def list_outcomes_endpoint(
    session_name: Optional[str] = None,
    agent_profile: Optional[str] = None,
    workflow_name: Optional[str] = None,
    limit: int = Query(default=50, ge=1, le=200),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """List recorded workflow outcomes newest-first (retrospector read path)."""
    from cli_agent_orchestrator.services.outcome_service import OutcomeService

    _require_learning_enabled()
    outcomes = OutcomeService().list_outcomes(
        session_name=session_name,
        agent_profile=agent_profile,
        workflow_name=workflow_name,
        limit=limit,
    )
    return {"outcomes": outcomes, "count": len(outcomes)}


@app.get("/fleet/status")
async def fleet_status_endpoint(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Read-only fleet summary for the web UI.

    Mirrors ``cao fleet status``: reaches the worker broker through
    ``FleetClient`` (``CAO_ELASTIC_BROKER_URL`` / ``CAO_ELASTIC_BROKER_TOKEN`` —
    one port-forward away on EKS) and returns the broker url, the live and
    cleanup-pending worker counts, and a lease-state histogram. The fleet routes on
    cao-server are all reads (this one and ``/fleet/workers``): ``fleet shutdown``
    and ``worker release`` are destructive and stay CLI/explicit actions, so there
    is no write path here.

    ``FleetClient`` raises ``click.ClickException`` both when no broker is
    configured (``from_env``) and when the broker is unreachable or errors; both
    surface here as 503 carrying the broker's own message, so the UI can show
    "fleet not reachable" rather than a generic 500. The blocking ``requests``
    calls run off the event loop via ``asyncio.to_thread``.
    """
    import asyncio
    from collections import Counter

    import click

    from cli_agent_orchestrator.utils.fleet import FleetClient

    def _collect() -> tuple[str, list]:
        client = FleetClient.from_env()
        return client.url, client.workers()

    try:
        broker_url, workers = await asyncio.to_thread(_collect)
    except click.ClickException as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=e.format_message()
        )

    counts = Counter(w.get("state", "unknown") for w in workers)
    return {
        "broker": broker_url,
        "live": sum(1 for w in workers if w.get("workload_present") is True),
        "cleanup_pending": sum(1 for w in workers if w.get("cleanup_pending") is True),
        "states": dict(counts),
    }


# Fields of a broker inventory row (the broker's WorkerStatus) and of a worker
# terminal that the fleet worker routes pass through. An ALLOWLIST, not a filter:
# anything the broker or the worker's cao-server adds later stays server-side until
# someone decides it is safe to show. Notably never forwarded: the broker token,
# the lease's release token / target host, and any node-proxy URL.
_FLEET_WORKER_FIELDS = (
    "worker_id",
    "state",
    "reason",
    "agent_profile",
    "provider",
    "age_seconds",
    "workload_present",
    "cleanup_pending",
    "lease_tracked",
)
_FLEET_TERMINAL_FIELDS = ("id", "name", "session_name", "agent_profile", "provider", "status")
# A worker id is interpolated into the broker's proxy path
# (/workers/{id}/api/...), so it must be a plain identifier: no '/', no '..'.
_FLEET_WORKER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
# Last-output preview cap; the full transcript stays one `cao worker attach` away.
_FLEET_LAST_OUTPUT_MAX_CHARS = 4000


def _pick(row: Any, fields: Tuple[str, ...]) -> Optional[Dict[str, Any]]:
    if not isinstance(row, dict):
        return None
    return {k: row.get(k) for k in fields}


@app.get("/fleet/workers")
async def fleet_workers_endpoint(
    include_settled: bool = Query(
        False, alias="all", description="Include settled leases (cao worker list --all)"
    ),
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """Read-only worker inventory for the web UI, mirroring ``cao worker list``.

    Returns ``{"broker", "workers": [...]}`` where each worker carries exactly
    ``_FLEET_WORKER_FIELDS``. Live workers only unless ``all=true``, as in the CLI.
    No broker configured, unreachable or erroring -> 503 with its message.
    """
    import click

    from cli_agent_orchestrator.utils.fleet import FleetClient

    def _collect() -> Tuple[str, list]:
        client = FleetClient.from_env()
        return client.url, client.workers()

    try:
        broker_url, workers = await asyncio.to_thread(_collect)
    except click.ClickException as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=e.format_message()
        )
    rows = [_pick(w, _FLEET_WORKER_FIELDS) for w in workers]
    if not include_settled:
        rows = [w for w in rows if w and w.get("workload_present") is True]
    return {"broker": broker_url, "workers": [w for w in rows if w]}


@app.get("/fleet/workers/{worker_id}")
async def fleet_worker_endpoint(
    worker_id: str,
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> Dict:
    """One worker's lease and what its agent is doing, mirroring ``cao worker status``.

    ``{"worker_id", "lease", "terminal", "terminal_error", "last_output"}``. ``lease``
    is the allowlisted inventory row or ``None`` (a broker restart forgets leases while
    the workload lives on); ``terminal`` the allowlisted terminal of the worker's own
    cao-server, read through the broker's proxy; ``last_output`` its last response,
    capped at ``_FLEET_LAST_OUTPUT_MAX_CHARS``. As in the CLI, a leased worker whose
    cao-server does not answer yet degrades to the lease with ``terminal_error`` set.
    Errors: malformed id 400; no lease AND no answering worker 404 (503 when the broker
    itself is unreachable or not configured).
    """
    import click

    from cli_agent_orchestrator.utils.fleet import BrokerRequestError, FleetClient

    if not _FLEET_WORKER_ID.match(worker_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="malformed worker id")

    def _collect() -> Dict[str, Any]:
        client = FleetClient.from_env()
        lease = next((w for w in client.workers() if w.get("worker_id") == worker_id), None)
        terminal = None
        last_output = None
        terminal_error = None
        if lease is None or lease.get("workload_present") is True:
            try:
                sole = client.sole_terminal(worker_id)
                terminal = client.terminal(worker_id, sole["id"])
                last_output = client.terminal_output(worker_id, sole["id"])
            except click.ClickException as exc:
                if lease is None:
                    raise
                terminal_error = exc.format_message()
        if isinstance(last_output, str) and len(last_output) > _FLEET_LAST_OUTPUT_MAX_CHARS:
            last_output = last_output[-_FLEET_LAST_OUTPUT_MAX_CHARS:]
        return {
            "worker_id": worker_id,
            "lease": _pick(lease, _FLEET_WORKER_FIELDS),
            "terminal": _pick(terminal, _FLEET_TERMINAL_FIELDS),
            "terminal_error": terminal_error,
            "last_output": last_output if isinstance(last_output, str) else None,
        }

    try:
        return await asyncio.to_thread(_collect)
    except BrokerRequestError as e:
        # Reached the broker and it said 4xx about this worker -> the worker is not there.
        # Unreachable (status None) or a broker 5xx is the fleet being unavailable.
        code = (
            status.HTTP_404_NOT_FOUND
            if e.status_code is not None and 400 <= e.status_code < 500
            else status.HTTP_503_SERVICE_UNAVAILABLE
        )
        raise HTTPException(status_code=code, detail=e.format_message())
    except click.ClickException as e:
        # from_env with no broker configured -> 503. Otherwise the worker answered but
        # has no (or more than one) terminal and no lease names it -> nothing to show.
        no_fleet = "No fleet configured" in e.format_message()
        raise HTTPException(
            status_code=(
                status.HTTP_503_SERVICE_UNAVAILABLE if no_fleet else status.HTTP_404_NOT_FOUND
            ),
            detail=e.format_message(),
        )


from cli_agent_orchestrator.models.task import (
    ApprovalInput,
    TaskDependencies,
    TaskInput,
    WorkerReport,
)


def _tasks_enabled() -> None:
    from cli_agent_orchestrator.services.settings_service import is_tasks_enabled

    if not is_tasks_enabled():
        raise HTTPException(status_code=404, detail="tasks disabled")


def _task_read_enabled(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_READ, SCOPE_WRITE, SCOPE_ADMIN)),
) -> None:
    _tasks_enabled()


def _task_write_enabled(
    _scopes: List[str] = Depends(require_any_scope(SCOPE_WRITE, SCOPE_ADMIN)),
) -> None:
    _tasks_enabled()


def _task_caller(caller_id: Optional[str]) -> str:
    if not caller_id or get_terminal_metadata(caller_id) is None:
        raise HTTPException(status_code=403, detail="active caller terminal required")
    return caller_id


_TaskResult = TypeVar("_TaskResult")


def _task_action(action: Callable[[], _TaskResult]) -> _TaskResult:
    try:
        return action()
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="task not found") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class _NoTaskPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


@app.get("/tasks", dependencies=[Depends(_task_read_enabled)])
def list_task_records() -> list[dict]:
    from cli_agent_orchestrator.services import task_service

    return task_service.list_tasks()


@app.post("/tasks", dependencies=[Depends(_task_write_enabled)], status_code=201)
def create_task_record(
    body: TaskInput,
    caller_id: Optional[str] = None,
) -> dict:
    from cli_agent_orchestrator.services import task_service

    actor = _task_caller(caller_id)
    terminal = get_terminal_metadata(actor)
    terminal_root = terminal.get("working_directory") if terminal else None
    try:
        if not terminal_root:
            raise ValueError("caller terminal has no working directory")
        root = os.path.realpath(terminal_root)
        if root in {os.path.sep, os.path.realpath(os.path.expanduser("~"))}:
            raise ValueError("unbounded caller directory")
        candidate = os.path.realpath(body.working_directory)
        if candidate == root:
            checked = root
        elif candidate.startswith(root + os.sep):
            checked = candidate
        else:
            raise ValueError("task directory outside caller directory")
        if not os.path.isdir(checked):
            raise ValueError("task directory does not exist")
    except (ValueError, OSError) as exc:
        raise HTTPException(
            status_code=400,
            detail="task working_directory must be inside the caller terminal's directory",
        ) from exc
    return _task_action(
        lambda: task_service.create(
            **{**body.model_dump(), "working_directory": checked}, actor=actor
        )
    )


@app.get("/tasks/{task_id}", dependencies=[Depends(_task_read_enabled)])
def get_task_record(
    task_id: str,
) -> dict:
    from cli_agent_orchestrator.services import task_service

    return _task_action(lambda: task_service.get(task_id))


@app.post("/tasks/{task_id}/approve", dependencies=[Depends(_task_write_enabled)])
def approve_task_record(
    task_id: str,
    body: ApprovalInput,
    caller_id: Optional[str] = None,
) -> dict:
    from cli_agent_orchestrator.services import task_service

    actor = _task_caller(caller_id)
    return _task_action(
        lambda: task_service.approve(task_id, actor=actor, check=body.check, version=body.version)
    )


@app.post("/tasks/{task_id}/dependencies", dependencies=[Depends(_task_write_enabled)])
def change_task_dependencies(
    task_id: str,
    body: TaskDependencies,
    caller_id: Optional[str] = None,
) -> dict:
    from cli_agent_orchestrator.services import task_service

    actor = _task_caller(caller_id)
    return _task_action(
        lambda: task_service.change_dependencies(task_id, actor=actor, **body.model_dump())
    )


@app.post("/tasks/{task_id}/status", dependencies=[Depends(_task_write_enabled)])
def report_task_status(
    task_id: str,
    body: WorkerReport,
    caller_id: Optional[str] = None,
) -> dict:
    from cli_agent_orchestrator.services import task_service

    actor = _task_caller(caller_id)
    return _task_action(
        lambda: task_service.report_status(task_id, actor=actor, **body.model_dump())
    )


@app.post("/tasks/{task_id}/evaluate", dependencies=[Depends(_task_write_enabled)])
def evaluate_task_record(
    task_id: str,
    body: Optional[_NoTaskPayload] = None,
    caller_id: Optional[str] = None,
) -> dict:
    from cli_agent_orchestrator.services import task_service

    return _task_action(lambda: task_service.evaluate(task_id, actor=_task_caller(caller_id)))


@app.post("/tasks/{task_id}/hold", dependencies=[Depends(_task_write_enabled)])
def hold_task_record(
    task_id: str,
    body: Optional[_NoTaskPayload] = None,
    caller_id: Optional[str] = None,
) -> dict:
    from cli_agent_orchestrator.services import task_service

    return _task_action(lambda: task_service.hold(task_id, actor=_task_caller(caller_id)))


@app.post("/tasks/{task_id}/cancel", dependencies=[Depends(_task_write_enabled)])
def cancel_task_record(
    task_id: str,
    body: Optional[_NoTaskPayload] = None,
    caller_id: Optional[str] = None,
) -> dict:
    from cli_agent_orchestrator.services import task_service

    return _task_action(lambda: task_service.cancel(task_id, actor=_task_caller(caller_id)))


@app.post("/tasks/{task_id}/check-change", dependencies=[Depends(_task_write_enabled)])
def request_task_check_change(
    task_id: str,
    body: ApprovalInput,
    caller_id: Optional[str] = None,
) -> dict:
    from cli_agent_orchestrator.services import task_service

    return _task_action(
        lambda: task_service.request_check_change(
            task_id, actor=_task_caller(caller_id), check=body.check
        )
    )


# Static file serving for built web UI.
# Anchored to the package via importlib.resources so it works for both
# editable installs (uv sync) and wheel installs (uv tool install, pip install).
from importlib.resources import files as _pkg_files

WEB_DIST = Path(str(_pkg_files("cli_agent_orchestrator") / "web_ui"))
if (WEB_DIST / "index.html").exists():
    from starlette.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=str(WEB_DIST), html=True), name="web")


def main():
    """Entry point for cao-server command."""
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="CLI Agent Orchestrator Server")
    parser.add_argument(
        "--agents-dir",
        type=str,
        default=None,
        help="Path to agents directory (overrides CAO_AGENTS_DIR env var)",
    )
    parser.add_argument("--host", type=str, default=None, help="Server host")
    parser.add_argument("--port", type=int, default=None, help="Server port")
    parser.add_argument(
        "--terminal",
        type=str,
        choices=["tmux", "herdr", "herdr-app"],
        default=None,
        help="Terminal backend to use, overriding terminal_backend in config.json",
    )
    parser.add_argument(
        "--decision",
        action="append",
        default=[],
        help="Point state override: <point>=off|shadow|on (repeatable)",
    )
    args = parser.parse_args()
    if args.decision:
        from cli_agent_orchestrator.decisions.settings import apply_flags

        try:
            apply_flags(args.decision)
        except ValueError as error:
            parser.error(str(error))

    if args.agents_dir:
        os.environ["CAO_AGENTS_DIR"] = args.agents_dir
        import cli_agent_orchestrator.constants as constants

        constants.KIRO_AGENTS_DIR = Path(args.agents_dir)
        logger.info(f"Using agents directory: {args.agents_dir}")

    # Resolve the backend before the server starts so the lifespan (and every
    # get_backend() consumer) sees the CLI-selected backend. Without --terminal,
    # the singleton stays lazy and BackendFactory reads config.json on first use.
    if args.terminal:
        from cli_agent_orchestrator.backends.factory import BackendFactory
        from cli_agent_orchestrator.backends.registry import set_backend

        set_backend(BackendFactory.create(backend_override=args.terminal))
        logger.info(f"Terminal backend overridden via --terminal: {args.terminal}")

    host = args.host or SERVER_HOST
    port = args.port or SERVER_PORT
    # Mirror --agents-dir above: export the resolved values so cao_server_env()
    # (read by the MCP-env forwarding in utils/mcp_resolution.py) sees this
    # launch's actual address, not whatever CAO_API_HOST/PORT happened to be
    # set to (or left at the 9889 default) before these flags were applied.
    # An IPv4 wildcard bind is not a usable client address, so agents are
    # pointed at loopback instead. "::" is left unmapped: asyncio binds an
    # IPv6-only listener for it, loopback (127.0.0.1) can't reach that
    # listener, and CAO_API_BASE_URL can't express an IPv6 host either, so
    # there is no address this code could forward that would actually work.
    if args.host:
        os.environ["CAO_API_HOST"] = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    if args.port:
        os.environ["CAO_API_PORT"] = str(port)
    # The lifespan records this port in the server lock's diagnostics (#406).
    app.state.server_port = port
    # Extend the CORS allowlist so a custom --host/--port still permits
    # same-host browser access without requiring CAO_CORS_ORIGINS. The
    # already-installed CORSMiddleware reads the list by reference, so
    # mutating it before uvicorn starts is sufficient. See issue #151.
    add_local_cors_origins(host, port)
    # --proxy-headers: trust X-Forwarded-Proto / X-Forwarded-For from
    # an upstream reverse proxy (Codespaces / devcontainers / nginx in
    # front of cao-server). Required for the WebSocket terminal viewer
    # over an HTTPS tunnel — without it uvicorn sees the raw HTTP
    # request and the browser's WSS upgrade fails. See issue #149.
    #
    # The forwarded-allow-ips list defaults to loopback (see
    # constants.TRUSTED_FORWARDER_IPS); operators behind a reverse
    # proxy opt into a wider range with CAO_FORWARDED_ALLOW_IPS. A
    # literal ``*`` is honoured and disables the check (matches the
    # existing CAO_WS_ALLOWED_CLIENTS="*" semantics).
    forwarded_ips = "*" if "*" in TRUSTED_FORWARDER_IPS else ",".join(TRUSTED_FORWARDER_IPS)
    # Credential query params (``?access_token=``, the WebSocket ``?token=``) are
    # scrubbed from uvicorn's request logs -- ``uvicorn.access`` for HTTP and
    # ``uvicorn.error`` for WebSocket handshakes -- by
    # ``install_access_log_redaction()``, installed in the app lifespan so both
    # ``cao-server`` and ``uvicorn ...:app`` are covered.
    from cli_agent_orchestrator.services.agui.ambient_run import install_uvicorn_exit_hook

    install_uvicorn_exit_hook()
    uvicorn.run(
        app,
        host=host,
        port=port,
        proxy_headers=True,
        forwarded_allow_ips=forwarded_ips,
    )


if __name__ == "__main__":
    main()
