"""Terminal service with workflow functions.

This module provides high-level terminal management operations that orchestrate
multiple components (database, tmux, providers) to create a unified terminal
abstraction for CLI agents.

Key Responsibilities:
- Terminal lifecycle management (create, get, delete)
- Provider initialization and cleanup
- Tmux session/window management
- Terminal output capture and message extraction

Terminal Workflow:
1. create_terminal() → Creates tmux window, initializes provider, starts logging
2. send_input() → Sends user message to the agent via tmux
3. get_output() → Retrieves agent response from terminal history
4. delete_terminal() → Cleans up provider, database record, and logging
"""

import asyncio
import functools
import hashlib
import json
import logging
import os
import secrets
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

import requests
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from cli_agent_orchestrator.backends.base import (
    HISTORY_UNAVAILABLE,
    HistoryUnavailableError,
    InputNotSentError,
    TerminalCleanupOutcome,
    TerminalNotFoundError,
    answer_wanted,
)
from cli_agent_orchestrator.backends.registry import get_backend

# Compatibility/test seam: creation no longer bulk-deletes with this helper, but older
# integrations/tests patch the imported symbol while exercising create_terminal. Keep the
# name exported from this module until that seam can be retired separately. ``isort: skip``
# keeps the line out of the merged import below so the ``noqa`` stays on this name only, and
# ``fmt: skip`` stops black from wrapping it, which would move both pragmas off the name.
from cli_agent_orchestrator.clients.database import delete_terminals_by_session  # noqa: F401  # isort: skip  # fmt: skip
from cli_agent_orchestrator.clients.database import (
    LAUNCH_TARGET_KINDS,
    SPAWN_PRIMITIVES,
    LaunchInput,
    SpawnEdgeInput,
    TerminalRecordCorruptError,
    close_open_edges_for_terminal,
    confirm_launch_started,
    count_runtime_allocated_terminals,
    create_inbox_message,
)
from cli_agent_orchestrator.clients.database import create_terminal as db_create_terminal
from cli_agent_orchestrator.clients.database import delete_idempotency_key
from cli_agent_orchestrator.clients.database import delete_terminal as db_delete_terminal
from cli_agent_orchestrator.clients.database import (
    finalize_launch_records as db_finalize_launch_records,
)
from cli_agent_orchestrator.clients.database import get_idempotency_record, get_kept_terminal
from cli_agent_orchestrator.clients.database import get_run_trace_id as db_get_run_trace_id
from cli_agent_orchestrator.clients.database import get_session_incarnation
from cli_agent_orchestrator.clients.database import (
    get_spawn_parent_info as db_get_spawn_parent_info,
)
from cli_agent_orchestrator.clients.database import (
    get_terminal_metadata,
    list_all_terminals,
    list_damaged_initial_delivery_terminal_ids,
    list_pending_deferred_init_external_owner_terminal_ids,
    list_pending_initial_delivery_terminal_ids,
    list_siblings_by_group_prefix,
    list_terminal_ids,
    list_terminals_by_session,
    mark_assign_edges_delivered,
    mark_terminal_identity_verified,
    repair_damaged_initial_delivery,
    terminal_id_in_use,
    update_last_active,
    update_terminal_deferred_init_external_owner,
    update_terminal_deferred_init_failure,
    update_terminal_deferred_init_runtime_reclaimed,
    update_terminal_description,
    update_terminal_group,
    update_terminal_initial_delivery,
    update_terminal_metadata,
    update_terminal_provider_variant,
    update_terminal_shell_command,
    update_terminals_session_incarnation,
)
from cli_agent_orchestrator.constants import (
    CALLBACK_TERMINAL_ID_ENV,
    CALLBACK_URL_ENV,
    FIFO_DIR,
    INBOX_HOLD_WARNING_MINUTES,
    INBOX_RECONCILE_INTERVAL,
    PIPE_LIVENESS_TAIL_LINES,
    SESSION_PREFIX,
    TERMINAL_LOG_DIR,
    TURN_START_CONFIRM_SECONDS,
)
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.delegation import DelegationEdge, EdgeState
from cli_agent_orchestrator.models.inbox import OrchestrationType
from cli_agent_orchestrator.models.kiro_engine import (
    KiroEngine,
    canonical_kiro_engine,
    resolve_kiro_engine,
)
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.models.provider_context import validate_profile_context
from cli_agent_orchestrator.models.terminal import (
    ProviderExitedInputBlockedError,
    Terminal,
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalLimitError,
    TerminalStatus,
)
from cli_agent_orchestrator.plugins import (
    PluginRegistry,
    PostCreateTerminalEvent,
    PostKillTerminalEvent,
    PostSendMessageEvent,
)
from cli_agent_orchestrator.providers import kiro_launch_home
from cli_agent_orchestrator.providers.base import (
    BaseProvider,
    ComposerPasteToken,
    OutputExtractionError,
    OutputExtractionRejected,
)
from cli_agent_orchestrator.providers.kiro_capabilities import (
    MISSING_FLAG_REMEDY,
    KiroCapabilities,
    KiroCapabilityError,
    KiroV3LaunchError,
    kiro_effort,
    kiro_effort_value,
    missing_flag_message,
    probe_kiro_capabilities,
    requested_kiro_capabilities,
)
from cli_agent_orchestrator.providers.kiro_cli import KiroAttestation, KiroCliProvider
from cli_agent_orchestrator.providers.kiro_identity import KiroAgentIdentityError
from cli_agent_orchestrator.providers.kiro_launch_home import (
    KiroGlobalHome,
    KiroLaunch,
    KiroLaunchHome,
    KiroLaunchRefusal,
    ResolvedKiroCli,
)
from cli_agent_orchestrator.providers.kiro_v3_schema import (
    KiroV3EngineSchema,
    KiroV3Refusal,
    KiroV3UnsupportedVersionError,
    KiroV3UnverifiedVersionError,
)
from cli_agent_orchestrator.providers.kiro_workspace import check_kiro_helper_workspace
from cli_agent_orchestrator.providers.manager import ProviderManager, provider_manager
from cli_agent_orchestrator.services import ephemeral_service, memory_briefing, worktree_service
from cli_agent_orchestrator.services.elastic_worker_gateway import (
    elastic_worker_gateway_headers,
)
from cli_agent_orchestrator.services.fifo_reader import fifo_manager
from cli_agent_orchestrator.services.herdr_inbox_registry import get_herdr_inbox_service
from cli_agent_orchestrator.services.install_service import (
    installed_kiro_agent_is_universal,
    installed_kiro_tools,
    installed_opencode_permission,
    kiro_install_predates_native_enforcement,
    require_kiro_agent_resolves,
)
from cli_agent_orchestrator.services.kiro_v3_launch import (
    require_kiro_v3_admissible,
    require_kiro_v3_launchable,
)
from cli_agent_orchestrator.services.memory_gateway import (
    memory_context_for_terminal,
    remote_memory_url,
)
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.services.plugin_dispatch import dispatch_plugin_event
from cli_agent_orchestrator.services.session_env import (
    clear_session_env,
    get_session_env,
    set_session_env,
)
from cli_agent_orchestrator.services.session_lock import session_lifecycle_lock
from cli_agent_orchestrator.services.settings_service import (
    SettingsUnreadableError,
    get_max_terminals,
    set_session_label,
)
from cli_agent_orchestrator.services.status_monitor import status_monitor
from cli_agent_orchestrator.services.step_output_store import _validate_key_part
from cli_agent_orchestrator.telemetry import launch as telemetry_launch
from cli_agent_orchestrator.utils import agent_profiles, delegation
from cli_agent_orchestrator.utils.delegation import (
    DelegationCeilingError,
    InstalledPolicyExceedsAllowlistError,
)
from cli_agent_orchestrator.utils.enforcement import NATIVE as NATIVE_ENFORCEMENT
from cli_agent_orchestrator.utils.enforcement import (
    PROVIDER_ENFORCEMENT,
    enforcement_for,
    native_providers,
)
from cli_agent_orchestrator.utils.ephemeral_capabilities import capability_for
from cli_agent_orchestrator.utils.path_validation import resolve_and_validate_path
from cli_agent_orchestrator.utils.paths import (
    WorkingDirectoryError,
    ensure_working_directory,
    validate_working_directory,
)
from cli_agent_orchestrator.utils.skills import build_skill_catalog
from cli_agent_orchestrator.utils.terminal import (
    generate_session_name,
    generate_terminal_id,
    generate_window_name,
)

if TYPE_CHECKING:
    from cli_agent_orchestrator.decisions.types import LaunchPlan


logger = logging.getLogger(__name__)

#: Every orchestration-type value that marks input as machine-originated, derived
#: from the enum rather than hand-enumerated (#896). The dialog guard in
#: ``send_input`` used to test ``{ASSIGN, HANDOFF}`` and ``SEND_MESSAGE`` walked
#: past it into an open AskUserQuestion dialog. Deriving the set means a member
#: added to ``OrchestrationType`` later inherits the guard the day it is defined;
#: test/services/test_orchestrated_input_guard_invariants.py pins that per member
#: and test/test_callsite_lint_rules.py refuses a return to a literal subset.
_ORCHESTRATED_INPUT_VALUES = frozenset(t.value for t in OrchestrationType)


def _orchestration_value(orchestration_type: "Optional[OrchestrationType]") -> str:
    """Normalize an orchestration type to the string the dialog guard tests.

    An operator typing by hand carries no type at all, which normalizes to ``""``
    and is therefore never in ``_ORCHESTRATED_INPUT_VALUES``.
    """
    return (
        orchestration_type.value
        if isinstance(orchestration_type, OrchestrationType)
        else str(orchestration_type or "")
    )


def _dialog_blocks_orchestrated_input(
    provider: Any,
    orchestration_type: "Optional[OrchestrationType]",
    current_status: TerminalStatus,
) -> bool:
    """Whether machine-originated input must not be submitted into this terminal now.

    The #896 predicate, in one place because it now has two enforcement sites and
    they must not drift:

    - :func:`dispatch_input`, which refuses the paste itself, and
    - :func:`redeliver_dropped_message_with_boundary`'s bare-Enter recovery, which
      submits what is already in the composer and so never reaches
      ``dispatch_input`` at all.

    Only a real ``answer_user_prompt`` call, or the operator typing by hand (no
    orchestration type), may resolve a prompt. Keeping the membership test derived
    from the enum means a member added to ``OrchestrationType`` inherits both
    sites the day it is defined; test/test_callsite_lint_rules.py refuses a return
    to a hand-written subset.
    """
    return (
        provider is not None
        and getattr(provider, "blocks_orchestrated_input_while_waiting_user_answer", False) is True
        and _orchestration_value(orchestration_type) in _ORCHESTRATED_INPUT_VALUES
        and current_status == TerminalStatus.WAITING_USER_ANSWER
    )


class _PaneDialogCheck(NamedTuple):
    """What :func:`_check_pane_for_unreported_dialog` found.

    ``held``: the input must not be sent: a dialog is on screen or, with
    ``unreadable``, was on the last screen that could be read.
    ``repeat``: this refusal falls in an episode whose start was already logged,
    so the caller logs its own refusal at DEBUG too. Never True without ``held``.
    """

    held: bool
    repeat: bool = False
    unreadable: bool = False


_NO_PANE_HOLD = _PaneDialogCheck(held=False)


@dataclass
class _PaneHold:
    """One hold episode. Times are ``_monotonic()`` readings."""

    started_at: float
    refreshed_at: float
    warned: bool = False
    # Counts every check that saw a dialog since this hold began. Only
    # ``note_dialog_sighting`` adds to it; ``_release_pane_hold`` compares it.
    sightings: int = 0
    # The queued message this hold keeps back, once the inbox has put it back: its
    # id and creation time. SQLite gives an id out again once the inbox table has
    # been emptied, so the id alone could name a later message.
    message: Optional[Tuple[int, datetime]] = None
    # The inbox is retrying that message now. Slow status and pane reads can make
    # one retry longer than the stale window.
    retrying: bool = False

    def expired(self, now: float) -> bool:
        return not self.retrying and now - self.refreshed_at > _PANE_HOLD_STALE_SECONDS


# Terminals the native-status pane check is currently holding (#896). Delivery
# is re-attempted on every herdr event while a dialog stays open, as often as
# every 3 seconds and for as long as the dialog does, which can be overnight.
# One hold episode is logged when it starts and when it ends; the attempts in
# between are refused the same way and logged at DEBUG.
#
# An episode starts when the check refuses an inbox delivery to a terminal with
# no entry here, and ends when a later check for that terminal, or
# ``end_pane_hold_if_clear``, reads the pane and finds no dialog. A check that
# could not read the pane refuses the input too while an episode is on, and
# starts or ends none. One that did not apply (operator input, another backend)
# leaves the entry alone. So does a refusal that nothing retries (an
# assign, a handoff, the re-send of a typed message): no later check would end
# an episode it started (#2126). Checks run on delivery worker threads, hence
# the lock. ``dismantle_terminal_runtime`` drops the entry.
_pane_check_holding: Dict[str, _PaneHold] = {}
_pane_check_holding_lock = threading.Lock()

# An entry that nothing refreshed for this many seconds has expired. Usually its
# message is no longer waiting (read with ``read_inbox``, for example), and the next
# hold is a new episode. The window is only for a hold that nobody retries. The
# inbox's own retry of the message in the hold continues it by message, however long
# ago the last retry was (a sweep waits for every receiver) and however long this
# one takes: see ``keep_pane_hold``. Between two retries that are further apart than
# this, the entry counts as expired: a refused direct ``send_message`` input then
# starts a new episode, which the message joins, and a read that finds no dialog
# ends the entry without a "released" line.
_PANE_HOLD_STALE_SECONDS = 4 * INBOX_RECONCILE_INTERVAL

# Why a pane-check refusal does not point at answer_user_prompt, in the words
# every message about one repeats. The tool reads the terminal's reported
# status and refuses unless it is waiting_user_answer; the pane check holds
# only when it is not.
_PANE_CHECK_ANSWER_USER_PROMPT_NOTE = (
    "answer_user_prompt cannot answer it: that tool acts only on a terminal whose "
    "reported status is waiting_user_answer."
)


def _monotonic() -> float:
    """The clock that times a hold; a seam for tests."""
    return time.monotonic()


def _hold_warning_due(hold: _PaneHold, now: float) -> Optional[float]:
    """How long the hold has lasted, given once, when its WARNING is due. Needs the lock."""
    lasted = now - hold.started_at
    if hold.warned or lasted < INBOX_HOLD_WARNING_MINUTES * 60:
        return None
    hold.warned = True
    return lasted


def _note_pane_hold(
    terminal_id: str,
    retried: bool,
    read_at: float,
    *,
    unreadable: bool,
) -> Tuple[_PaneDialogCheck, Optional[float]]:
    """Record one pane check that must not send; return ``(check, warn_after)``.

    ``unreadable``: the read failed, so it says nothing about a dialog. The input
    is held only if an episode is on. ``read_at`` is when the read began: a read
    can hang for longer than the stale window, and an episode that was on then is
    still on. The dialog itself is already counted (``note_dialog_sighting``).

    ``check.repeat`` is whether an episode was already on. ``warn_after`` is how
    many seconds the episode has lasted, given once per episode, on the first retry
    past INBOX_HOLD_WARNING_MINUTES, and None otherwise.
    """
    with _pane_check_holding_lock:
        now = _monotonic()
        hold = _pane_check_holding.get(terminal_id)
        if hold is not None and hold.expired(read_at):
            hold = None
        if hold is None and unreadable:
            return _NO_PANE_HOLD, None
        check = _PaneDialogCheck(held=True, repeat=hold is not None, unreadable=unreadable)
        if not retried:
            # Leaves even an expired entry: its message may still be waiting for a retry.
            return check, None
        if hold is None:
            _pane_check_holding[terminal_id] = _PaneHold(started_at=now, refreshed_at=now)
            return check, None
        hold.refreshed_at = now
        return check, _hold_warning_due(hold, now)


def note_pane_hold_message(terminal_id: str, message_id: int, created_at: datetime) -> None:
    """Record that the terminal's hold keeps back this queued message."""
    with _pane_check_holding_lock:
        hold = _pane_check_holding.get(terminal_id)
        if hold is not None:
            hold.message = (message_id, created_at)


def keep_pane_hold(terminal_id: str, message_id: int, created_at: datetime) -> None:
    """Continue the terminal's hold if this message, which the inbox retries now, is in it.

    The hold cannot expire until ``pane_hold_retry_ended``, so the caller must call
    that when the attempt is over. The delivery lock allows one attempt at a time.
    """
    with _pane_check_holding_lock:
        hold = _pane_check_holding.get(terminal_id)
        if hold is not None and hold.message == (message_id, created_at):
            hold.retrying = True


def pane_hold_retry_ended(terminal_id: str) -> None:
    """Start the stale window of the hold that ``keep_pane_hold`` continued, if it is still on."""
    with _pane_check_holding_lock:
        hold = _pane_check_holding.get(terminal_id)
        if hold is not None and hold.retrying:
            hold.retrying = False
            hold.refreshed_at = _monotonic()


def _current_pane_hold(terminal_id: str) -> Optional[Tuple[_PaneHold, int]]:
    """The terminal's hold and its ``sightings`` now, for ``_release_pane_hold`` after a read."""
    with _pane_check_holding_lock:
        hold = _pane_check_holding.get(terminal_id)
        return None if hold is None else (hold, hold.sightings)


def note_dialog_sighting(terminal_id: str) -> None:
    """Record that a check saw a user-answer dialog in this terminal, if a hold is on.

    The one place that counts a sighting. Everything that can see a dialog calls it,
    whatever it then does with the answer (#2126): ``StatusMonitor.get_status``, so
    every status reader; ``_screen_shows_dialog``, so every pane read that asks the
    provider; the direct status probe; and the herdr event services. A new reader
    that goes around those must call it too.

    A slower read that began before the sighting can still return the clear screen from
    before that dialog; the count tells ``_release_pane_hold`` not to trust it.

    Not called for the tmux output pipeline (``StatusMonitor``'s own detection), because
    a hold needs a backend with native status, nor by a provider's ``initialize``, because
    no input has been held yet. A status row read back from the database is not a new
    sighting: the herdr event that wrote it was counted.

    Takes only the hold lock, briefly; safe from any thread and the event loop.
    """
    with _pane_check_holding_lock:
        hold = _pane_check_holding.get(terminal_id)
        if hold is not None:
            hold.sightings += 1


def _screen_shows_dialog(terminal_id: str, provider: Any, pane_text: str) -> Any:
    """The provider's ``shows_user_answer_dialog`` for a pane just read, counted if True."""
    shows_dialog = provider.shows_user_answer_dialog(pane_text)
    if shows_dialog is True:
        note_dialog_sighting(terminal_id)
    return shows_dialog


def _release_pane_hold(terminal_id: str, before: Optional[Tuple[_PaneHold, int]]) -> bool:
    """End the hold that was on before a screen without a dialog was read (``before``).

    Not if a dialog was counted (``_PaneHold.sightings``) or started a new hold during
    the read: the clear screen can be older than that dialog. Then this returns True,
    and a caller that would type must treat the pane as held. The next check decides.
    A dialog seen while no hold is on, by a check that starts none (a status read, a
    refused assign or handoff), leaves nothing to compare, so it is not noticed here.
    An expired hold was over before this read, so it gets no line.
    """
    with _pane_check_holding_lock:
        current = _pane_check_holding.get(terminal_id)
        if current is None:
            return False
        if before is None:
            return True
        hold, sightings = before
        if current is not hold or hold.sightings != sightings:
            return True
        del _pane_check_holding[terminal_id]
        released = not hold.expired(_monotonic())
    if released:
        logger.info(
            "Native-status pane check released %s: no dialog on screen any more", terminal_id
        )
    return False


def _read_visible_pane(metadata: Dict[str, Any]) -> Any:
    """The current screen, escapes stripped. A dialog is drawn at the bottom of it.

    The same bounded read the composer check uses.
    """
    return get_backend().get_history(
        metadata["tmux_session"],
        metadata["tmux_window"],
        strip_escapes=True,
        visible_only=True,
    )


def _warn_pane_hold_lasts(terminal_id: str, lasted: float, failure: Optional[str]) -> None:
    """Write the one WARNING of a hold; ``failure`` is why its pane cannot be read now."""
    # Once per hold, as far as this server process knows: the record is in
    # memory, so a restart times a hold again from zero and can warn again.
    logger.warning(
        "Native-status pane check has held input to %s for %s: its screen %s. "
        "Messages for it wait until CAO reads a screen there without a dialog. %s",
        terminal_id,
        (f"{int(lasted)} seconds" if lasted < 60 else f"{round(lasted / 60, 1):g} minutes"),
        (
            "still reads as an open user-answer dialog"
            if failure is None
            else f"read as an open user-answer dialog and now cannot be read ({failure})"
        ),
        (
            "Look at the pane and type into it to clear the dialog. If no dialog is open, "
            "type there too: the hold ends when the screen no longer reads as one"
            if failure is None
            else "Look at the pane: if a dialog is open, type into it to clear it. If not, "
            "find out why herdr cannot read the pane: the hold ends after a good read"
        ),
    )


def end_pane_hold_if_clear(terminal_id: str) -> None:
    """End a hold whose dialog is gone, for a terminal that cannot take input now.

    While the agent works, no delivery gets as far as the pane check, so a
    dialog that was answered would share its hold with the next one (#2126). The
    screen decides, not the status: herdr's ``done`` reads as PROCESSING during
    the flush wait, with the dialog still open. A dialog that it finds is counted, so
    that a slower read of an older, clear screen does not end the hold. Reads nothing
    unless a hold is on. A read that fails leaves the hold alone. Blocking; never raises.

    A hold that goes on gets its one WARNING here too, but only while the inbox
    retries its message: no other hold is known to keep a message waiting.
    """
    hold = _current_pane_hold(terminal_id)
    if hold is None:
        return
    failure: Optional[str] = None
    try:
        metadata = get_terminal_metadata(terminal_id)
        provider = provider_manager.get_provider(terminal_id)
        if not metadata or provider is None:
            return
        pane_text = _read_visible_pane(metadata)
        if not isinstance(pane_text, str) or not pane_text.strip():
            failure = "empty read"
        else:
            shows_dialog = _screen_shows_dialog(terminal_id, provider, pane_text)
            if shows_dialog is False:
                _release_pane_hold(terminal_id, hold)
            if shows_dialog is not True:
                return
    except Exception as exc:  # noqa: BLE001 - whatever failed, the hold stays on
        logger.debug("Could not re-check the held pane of %s: %s", terminal_id, exc)
        failure = str(exc) or type(exc).__name__
    with _pane_check_holding_lock:
        current = _pane_check_holding.get(terminal_id)
        if current is None or not current.retrying:
            return
        lasted = _hold_warning_due(current, _monotonic())
    if lasted is not None:
        _warn_pane_hold_lasts(terminal_id, lasted, failure)


def _pane_shows_dialog_native_status_missed(
    terminal_id: str,
    provider: Any,
    orchestration_type: "Optional[OrchestrationType]",
    metadata: Optional[Dict[str, Any]] = None,
) -> bool:
    """:func:`_check_pane_for_unreported_dialog` as a plain yes or no.

    For a caller that does not log per attempt and so has no use for ``repeat``.
    """
    return _check_pane_for_unreported_dialog(
        terminal_id, provider, orchestration_type, metadata
    ).held


def _provider_can_see_dialogs(provider: Any) -> bool:
    """False only when ``provider`` inherits ``BaseProvider.shows_user_answer_dialog``.

    The inherited method answers False for every pane, so reading one for it
    buys nothing. Anything else, a stand-in object included, is asked.
    """
    return (
        getattr(type(provider), "shows_user_answer_dialog", None)
        is not BaseProvider.shows_user_answer_dialog
    )


def _check_pane_for_unreported_dialog(
    terminal_id: str,
    provider: Any,
    orchestration_type: "Optional[OrchestrationType]",
    metadata: Optional[Dict[str, Any]] = None,
    *,
    retried: bool = False,
) -> _PaneDialogCheck:
    """Whether the pane shows a user-answer dialog the backend's status did not report.

    #896 case 2. On a backend that supplies native agent status (herdr), the
    status the guard above acts on was never read off the screen, and herdr has
    reported ``idle`` and ``done`` with a Claude Code dialog open. So for the
    input ``_dialog_blocks_orchestrated_input`` would refuse had the status said
    WAITING_USER_ANSWER, read the visible screen once, here, and ask the provider.

    ``supports_event_inbox()`` is the signal for "status is native": it is the
    same test ``status_monitor.get_status`` uses to derive status from the
    backend instead of the pane. On tmux it is False, so nothing is captured and
    nothing changes. A provider that inherits the base
    ``shows_user_answer_dialog`` cannot answer, so its pane is not read at all
    (``_provider_can_see_dialogs``). The ``is True`` tests keep a stand-in
    object's truthy non-answer out.

    With no hold on, fails open on purpose: a pane read that raises or comes back
    empty returns False and the send proceeds as it did before this check existed.
    This is a backstop for a wrong status, and a herdr CLI hiccup must not become an
    inbox that never drains. While a hold is on that has not expired, the last
    screen that could be read showed a dialog, so an unreadable pane counts as
    still held: a long dialog meets a failed read sooner or later, and the text
    would go into it. A clear screen is refused too if another check found a dialog
    in a hold while it was being read: the clear screen can be the older of the two.

    ``retried``: the caller sends this input again after a refusal, as the inbox
    does. Only such a refusal starts or continues a hold episode.

    Logging: the first hold of an episode is one INFO line, the holds that
    follow while the dialog stays open are the same line at DEBUG and come back
    with ``repeat=True``, and the first successful read that finds no dialog is
    one INFO line saying the hold was released. An episode that lasts
    INBOX_HOLD_WARNING_MINUTES gets one WARNING. A refusal that is not retried
    is logged at INFO unless an episode is on. See ``_pane_check_holding``. A
    read that fails neither starts nor ends an episode; a held one continues it.
    """
    # Same provider and input condition as the status guard, by construction.
    if not _dialog_blocks_orchestrated_input(
        provider, orchestration_type, TerminalStatus.WAITING_USER_ANSWER
    ):
        return _NO_PANE_HOLD
    if not _provider_can_see_dialogs(provider):
        return _NO_PANE_HOLD
    read_at = _monotonic()
    failure: Optional[str] = None
    newer_dialog = False
    try:
        backend = get_backend()
        if backend.supports_event_inbox() is not True:
            return _NO_PANE_HOLD
        if metadata is None:
            metadata = get_terminal_metadata(terminal_id)
        if not metadata:
            return _NO_PANE_HOLD
        hold = _current_pane_hold(terminal_id)
        pane_text = _read_visible_pane(metadata)
        if not isinstance(pane_text, str) or not pane_text.strip():
            failure = "empty read"
        elif _screen_shows_dialog(terminal_id, provider, pane_text) is not True:
            newer_dialog = _release_pane_hold(terminal_id, hold)
            if not newer_dialog:
                return _NO_PANE_HOLD
    except Exception as exc:  # noqa: BLE001 - whatever failed, the screen is unknown
        failure = str(exc) or type(exc).__name__
    check, lasted = _note_pane_hold(
        terminal_id,
        retried,
        read_at,
        unreadable=failure is not None,
    )
    if not check.held:
        logger.warning(
            "Could not read the pane of %s to check for an open dialog (%s); "
            "sending on the backend's status alone",
            terminal_id,
            failure,
        )
        return check
    # One line that only this check writes, so a hold by it can be told
    # apart from a hold by the status guard. The pane itself is not logged.
    logger.log(
        logging.DEBUG if check.repeat else logging.INFO,
        "Native-status pane check held input to %s: %s",
        terminal_id,
        (
            "another check found a user-answer dialog on screen while this one read the pane"
            if newer_dialog
            else (
                "a user-answer dialog is open on screen that the backend's status did not report"
                if failure is None
                else f"its pane could not be read ({failure}), and the last screen that could be "
                "read showed a user-answer dialog"
            )
        ),
    )
    if lasted is not None:
        _warn_pane_hold_lasts(terminal_id, lasted, failure)
    return check


_DEFERRED_INIT_FAILURE_MESSAGE_MAX = 4096
_DEFERRED_INIT_FAILURE_SCAN_MAX = 16384
_DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS = 3
_DEFERRED_INIT_FAILURE_FALLBACK_SUFFIX = ".deferred-init-failure.json"
_DEFERRED_INIT_COMPLETE_FALLBACK_SUFFIX = ".deferred-init-complete"
_DEFERRED_INIT_SIDECAR_LOCK = threading.RLock()


class IdempotencyKeyNotFound(Exception):
    """A ``lookup_only`` create found no live terminal for its idempotency key.

    Review on PR #773. Surfaced as HTTP 404 by both create endpoints. Since
    issue #944 this also covers a key that IS in use but by a different request:
    keys are scoped by request fingerprint (see ``_scoped_idempotency_key``), so
    an unused key and a key held by someone else are the same empty slot and
    answer the same 404. Not a ``ValueError``: ``create_session`` maps
    ``ValueError`` to 400 and ``create_terminal_in_session`` maps it to 404, and
    in ``create_session`` that arm sits FIRST, so a ``ValueError`` subclass would
    be swallowed into a 400 before this exception's own arm could see it.
    """


class IdempotentCreateFailed(Exception):
    """A replay found that the original create for its key failed to initialize.

    Review on PR #773. Surfaced as HTTP 424 by both create endpoints, so a
    caller can tell "the create you are replaying failed, here is why" from an
    ordinary server error and report that cause instead of retrying. The failed
    create has already been rolled back; this allocates nothing.

    ``terminal_id`` is set when that rollback kept the failed terminal's row
    because its provider deferred cleanup (issue #943): the row is then the
    only handle an operator has to find and delete it.

    ``detail`` is the caller-facing message, kept as its own field so the 424
    reads exactly what was built for the caller rather than the exception's
    string form.
    """

    def __init__(self, message: str, terminal_id: Optional[str] = None) -> None:
        super().__init__(message)
        self.detail = message
        self.terminal_id = terminal_id


def _failed_replay_error(
    terminal_id: str, idempotency_key: str, error: BaseException
) -> IdempotentCreateFailed:
    """Build the replay's error for a failed original, naming a retained row.

    The waiter settles only after the original's rollback, so a row that still
    exists here was kept on purpose (a deferred provider cleanup) and is
    surfaced so it can be removed (issue #943).
    """
    message = (
        f"terminal {terminal_id!r} for idempotency_key "
        f"{idempotency_key!r} failed to initialize: {error}"
    )
    try:
        get_terminal(terminal_id)
    except ValueError:
        return IdempotentCreateFailed(message)
    except TerminalRecordCorruptError as exc:
        # The row exists, so it was retained, but a DELETE reads it and fails too.
        return IdempotentCreateFailed(
            f"{message}; its terminal record was retained but cannot be deleted until it "
            f"is repaired: {exc}",
            terminal_id=terminal_id,
        )
    return IdempotentCreateFailed(
        f"{message}; its terminal record was retained because provider cleanup was "
        "deferred: delete it using this terminal_id",
        terminal_id=terminal_id,
    )


# Upper bound (bytes) on a single offset-ranged read of a terminal log
# (U5 / #504, BR-2). ``read_output_range`` clamps its ``length`` to this so a
# caller (playback fetching output around a selected event) can never trigger
# an unbounded read of a large log file. 1 MiB is a defensible ceiling: it is
# far larger than any realistic per-event output window (the rolling
# STATE_BUFFER_MAX is only 8 KiB) yet bounds the worst-case allocation and
# response size to a fixed, predictable amount regardless of on-disk log size.
TERMINAL_RANGE_MAX_LENGTH = 1024 * 1024

# Timeout (seconds) for the cross-node deferred-failure notification POST to a
# remote supervisor's inbox. Runs on a worker thread, so a slow peer only
# delays this one notification — but still bounded so a black-holed node can't
# pin the thread.
CROSS_NODE_NOTIFY_TIMEOUT = 10.0


def _bind_decision_launch(plan: "LaunchPlan | None", **values: Any) -> None:
    if plan is not None:
        try:
            from cli_agent_orchestrator.decisions.engine import bind_launch

            bind_launch(plan, **values)
        except Exception:
            logger.warning("Decision launch bind failed", exc_info=True)


def _classify_launch_target_kind(
    source: "agent_profiles.ProfileSource", env_vars: Optional[dict] = None
) -> str:
    """Issue #1082's target_kind vocabulary (installed/ephemeral/workflow).

    Deliberately independent of ``decisions/targets.py``'s ``TargetKind``,
    which still has no ``workflow`` member at #1076 (merged at 2192bd43): it
    labels a workflow step's own decision record with the bare string
    ``"workflow"``, outside the enum. For installed/ephemeral the two stay
    equivalent by construction -- both resolve from the same reserved-name
    check (``routes_to_ephemeral_store``) -- but this function reuses only
    the already-resolved profile ``source`` the launch path computed for
    itself, rather than re-deriving it from the name.

    This function's ``"workflow"`` is WIDER than #1076's: it fires on any
    terminal launched with ``CAO_WORKFLOW_RUN_ID`` in its env, which also
    covers YAML engine steps (``services/workflow_service.py``), not only a
    live script run's own step (``launch_owner("run_step", ...)`` ->
    ``script_step_of``). The two vocabularies are not merged; this is a
    provisional choice for issue #1082, which leaves the question open.

    The result is always a member of ``LAUNCH_TARGET_KINDS``; callers that
    write it still check that against the database module's tuple rather
    than trusting this function's return type, so a future change to this
    classifier that drifted from that vocabulary would fail closed instead
    of writing silently.
    """
    if env_vars and env_vars.get("CAO_WORKFLOW_RUN_ID"):
        return "workflow"
    if source is agent_profiles.ProfileSource.EPHEMERAL:
        return "ephemeral"
    return "installed"


def _terminal_parent_payload(edge: SpawnEdgeInput) -> Dict[str, Any]:
    """The ``parent`` object of a ``terminal.created`` event (``TerminalParent``)."""
    return {
        "version": 1,
        "terminal_id": edge.parent_terminal_id,
        "launch_id": edge.parent_launch_id,
        "run_id": edge.run_id,
        "primitive": edge.primitive,
        "source": edge.parent_source,
    }


class LaunchNotSavedError(RuntimeError):
    """The terminal row and its launch record could not be written, so nothing was started."""


def _known_launch_target_kind(target_kind: str) -> Optional[str]:
    """``target_kind``, or None (logged) when it is not one of ``LAUNCH_TARGET_KINDS``.

    A launch is never refused for a kind the vocabulary does not recognize.
    """
    if target_kind in LAUNCH_TARGET_KINDS:
        return target_kind
    logger.warning(
        f"Launch record target_kind {target_kind!r} is not one of "
        f"LAUNCH_TARGET_KINDS {LAUNCH_TARGET_KINDS}; recording no kind"
    )
    return None


def _new_trace_id() -> str:
    return secrets.token_hex(16)


def _new_span_id() -> str:
    return secrets.token_hex(8)


def _spawn_root_reason(spawn_primitive: str, caller_ceiling: Optional[list[str]]) -> str:
    # A ceiling asserted by a client is a cross-node inbound create (#948); it
    # wins over the primitive because an operator-shaped remote create has no
    # local operator.
    if caller_ceiling is not None:
        return "remote_inbound"
    if spawn_primitive in ("operator_launch", "operator_add"):
        return "operator"
    if spawn_primitive == "scheduled_flow":
        return "scheduled_flow"
    return "unknown"


def _resolve_spawn_parent(
    *,
    caller_id: Optional[str],
    delegating_terminal_id: Optional[str],
    env_vars: Optional[dict[str, str]],
    launched_from_terminal_id: Optional[str],
    spawn_primitive: str,
    caller_ceiling: Optional[list[str]],
    lineage_run_id: Optional[str] = None,
) -> SpawnEdgeInput:
    """Resolve one launch's lineage edge (Data Foundation P0). Never raises.

    Fallback order: ``caller_id`` -> ``delegating_terminal_id`` -> the workflow
    run in ``CAO_WORKFLOW_RUN_ID`` -> ``launched_from_terminal_id`` (only when it
    names a local terminal row) -> an explicit root with a reason. The result
    is lineage only: nothing here routes a callback or bounds a tool.
    """
    try:
        return _resolve_spawn_parent_unguarded(
            caller_id=caller_id,
            delegating_terminal_id=delegating_terminal_id,
            env_vars=env_vars,
            launched_from_terminal_id=launched_from_terminal_id,
            spawn_primitive=spawn_primitive,
            caller_ceiling=caller_ceiling,
            lineage_run_id=lineage_run_id,
        )
    except Exception:
        logger.warning("Spawn parent resolution failed; recording a root edge", exc_info=True)
        return SpawnEdgeInput(
            primitive=spawn_primitive if spawn_primitive in SPAWN_PRIMITIVES else "unknown",
            parent_source="root",
            parent_terminal_id=None,
            parent_launch_id=None,
            root_reason="unknown",
            run_id=None,
            trace_id=_new_trace_id(),
            span_id=_new_span_id(),
            parent_span_id=None,
        )


def _resolve_spawn_parent_unguarded(
    *,
    caller_id: Optional[str],
    delegating_terminal_id: Optional[str],
    env_vars: Optional[dict[str, str]],
    launched_from_terminal_id: Optional[str],
    spawn_primitive: str,
    caller_ceiling: Optional[list[str]],
    lineage_run_id: Optional[str] = None,
) -> SpawnEdgeInput:
    primitive = spawn_primitive
    if primitive not in SPAWN_PRIMITIVES:
        logger.warning(
            f"spawn_primitive {primitive!r} is not one of SPAWN_PRIMITIVES; recording 'unknown'"
        )
        primitive = "unknown"
    # An inbound create on a worker node: its parent lives on another node.
    if caller_ceiling is not None and primitive in ("handoff", "assign"):
        primitive = f"remote_{primitive}"
    # ``lineage_run_id`` names the real run when ``CAO_WORKFLOW_RUN_ID`` is only a
    # private execution key (a single-step replay's nonced output slot).
    run_id = lineage_run_id or (env_vars or {}).get("CAO_WORKFLOW_RUN_ID") or None

    parent_terminal_id: Optional[str] = None
    parent_source = "root"
    if caller_id:
        parent_terminal_id, parent_source = caller_id, "caller"
    elif delegating_terminal_id:
        parent_terminal_id, parent_source = delegating_terminal_id, "delegating"
    elif run_id:
        parent_source = "workflow_run"
    elif launched_from_terminal_id:
        info = db_get_spawn_parent_info(launched_from_terminal_id)
        if info.terminal_exists:
            parent_terminal_id, parent_source = launched_from_terminal_id, "shell_env"

    parent_launch_id: Optional[int] = None
    trace_id: Optional[str] = None
    parent_span_id: Optional[str] = None
    if parent_terminal_id is not None:
        info = db_get_spawn_parent_info(parent_terminal_id)
        parent_launch_id, trace_id, parent_span_id = info.launch_id, info.trace_id, info.span_id
    elif parent_source == "workflow_run" and run_id:
        trace_id = db_get_run_trace_id(run_id)
    return SpawnEdgeInput(
        primitive=primitive,
        parent_source=parent_source,
        parent_terminal_id=parent_terminal_id,
        parent_launch_id=parent_launch_id,
        root_reason=(
            _spawn_root_reason(primitive, caller_ceiling) if parent_source == "root" else None
        ),
        run_id=run_id,
        trace_id=trace_id or _new_trace_id(),
        span_id=_new_span_id(),
        parent_span_id=parent_span_id,
    )


def _finalize_launch_best_effort(
    terminal_id: str, *, end_reason: str, launch_uid: Optional[str] = None
) -> None:
    """Finalize a launch record outside a row delete (issue #1082).

    ``launch_uid`` is the one the caller got at create or read with the row; None
    only for a row from before it existed (``finalize_launch_records``).

    ``db_finalize_launch_records`` already swallows its own exceptions; this
    second layer keeps a bad value from failing the caller.
    """
    try:
        db_finalize_launch_records([terminal_id], end_reason, {terminal_id: launch_uid})
    except Exception:
        logger.warning("Launch record finalize failed for %s", terminal_id, exc_info=True)


def resolve_launch_provider(launch_plan: "LaunchPlan | None", provider: str) -> str:
    """Resolve the CLI this launch runs on (#1099).

    Only the engine sets ``launch_plan.provider``, for a claimed ephemeral launch that a
    ``provider.route`` answer routed. The request's provider stays the claim's identity: the
    idempotency fingerprint, the ephemeral launch checks and the bind compare it unchanged.
    """
    return launch_plan.provider if launch_plan and launch_plan.provider else provider


def resolve_launch_model(
    model: Optional[str], profile: Optional[AgentProfile], launch_plan: "LaunchPlan | None" = None
) -> Optional[str]:
    """Resolve the model CAO passes to a provider for this launch."""
    if launch_plan is not None and launch_plan.provider is not None:
        # #1099: a routed launch's profile names the fallback provider's model id, so only
        # the plan can name the model the decided provider runs.
        return model or launch_plan.model
    return (
        model
        or (launch_plan.model if launch_plan else None)
        or (profile.model if profile else None)
    )


def resolve_launch_effort(launch_plan: "LaunchPlan | None" = None) -> Optional[str]:
    """Resolve the effort CAO passes to a provider for this launch (#1068 C, #1083).

    Unlike the model, effort is never a per-call override or a profile-level default read
    here: a provider falls back to its own profile config (``claudeConfig.effort``,
    ``codexConfig.model_reasoning_effort``) when this is ``None``. A decided effort reaches
    the provider only through the plan, never through a rewritten live profile.
    """
    return launch_plan.effort if launch_plan else None


# Track terminals that have already received memory injection (first message only).
_memory_injected_terminals: set = set()
_memory_injected_lock = threading.Lock()

_CURRENT_COMPOSER_PROBE_MAX_CHARS = 64

# Strong references to in-flight deferred-init background tasks. asyncio keeps
# only a WEAK reference to tasks from loop.create_task, so without this a
# deferred provider.initialize() + input-send task could be GC'd mid-run,
# silently leaving a worker uninitialized. Tasks drop themselves on completion.
_deferred_init_tasks: set = set()

# Terminals whose deferred initial message has been ACCEPTED but not yet
# dispatched to the pane. Written on the event loop by _schedule_deferred_init,
# read from worker threads by the status-reporting helpers below, hence the lock
# (mirrors _memory_injected_lock above).
_pending_initial_delivery: set = set()
_pending_initial_delivery_lock = threading.Lock()

# Statuses a poller may read as "there is nothing left to wait for". While an
# initial message is still pending these are exactly the readings that must not
# escape: see reported_status().
_COMPLETABLE_STATUSES = (TerminalStatus.IDLE, TerminalStatus.COMPLETED)


def _mark_initial_delivery_pending(terminal_id: str) -> None:
    """Record that an accepted initial message has not been dispatched yet."""
    with _pending_initial_delivery_lock:
        _pending_initial_delivery.add(terminal_id)


def _clear_initial_delivery_pending(terminal_id: str) -> None:
    """Release the pending mark. Idempotent — every exit path may call it.

    Releasing it lifts the ``reported_status`` mask, so the status a client reads changes
    (``unknown`` becomes the real idle/completed) without the monitor's status changing, and
    so without a ``terminal.<id>.status`` event. The release is therefore announced on the
    in-process bus (``terminal.<id>.delivery``, once, metadata only) so a live view can
    refresh. Best effort: a bus that cannot publish never affects the release.
    """
    with _pending_initial_delivery_lock:
        was_pending = terminal_id in _pending_initial_delivery
        _pending_initial_delivery.discard(terminal_id)
    if was_pending:
        try:
            from cli_agent_orchestrator.services.event_bus import bus

            bus.publish(f"terminal.{terminal_id}.delivery", {"pending": False})
        except Exception:  # noqa: BLE001
            logger.debug("initial-delivery release of %s not announced", terminal_id)


def initial_delivery_pending(terminal_id: str) -> bool:
    """True while an accepted initial message has not reached the pane yet."""
    with _pending_initial_delivery_lock:
        return terminal_id in _pending_initial_delivery


def reported_status(terminal_id: str, status: TerminalStatus) -> TerminalStatus:
    """Mask a completable status while the initial message is still undispatched.

    PR #566 review (haofeif), P1. A client that polls for completion decides
    "done" from the terminal's status alone, and every such poller needs the same
    thing: evidence that is causally DOWNSTREAM of the send it is waiting on.
    Provider startup does not qualify. On the deferred path the pane can sit at a
    perfectly genuine IDLE for seconds after ``initialize()`` returns while
    ``_schedule_deferred_init`` resolves shell_baseline and metadata and
    ``send_input`` runs ``inject_memory_context`` — all strictly BEFORE any
    keystroke is dispatched. A poller sampling that window sees a stable IDLE and
    concludes the agent finished a task it was never given: the synchronous
    ``cao launch`` printed empty output and exited 0.

    Reporting UNKNOWN closes that window at the source, for every client at once,
    rather than asking each one to remember to wait for a separate handshake.
    UNKNOWN is the honest reading — the terminal exists but is not tracking the
    task yet — and pollers already treat it as neither progress nor completion
    (``utils.terminal.poll_until_done``, ``services.agent_step``), so no number
    of pre-dispatch samples can satisfy an idle gate.

    Deliberately NOT masked:

    - **WAITING_USER_ANSWER / PROCESSING / ERROR.** Masking WAITING_USER_ANSWER
      would hide a pane genuinely parked on a prompt, which is the one state an
      operator has to see to clear it (and which ``send_input``'s own guard turns
      into a TerminalInputBlockedError that releases the pending mark anyway).
      Letting it through is harmless here: it flips a poller's "has started" flag
      early, but with IDLE masked no idle streak can accumulate to act on it.
    - **The internal callers of ``status_monitor.get_status``.** send_input's
      ERROR/WAITING_USER_ANSWER guards, inbox/flow/memory services and the
      deferred path's own retry loop all need the RAW state; masking there would
      change delivery decisions, not just reporting. This is a reporting-layer
      concern only, applied where a status crosses the API boundary.
    """
    if status in _COMPLETABLE_STATUSES and initial_delivery_pending(terminal_id):
        return TerminalStatus.UNKNOWN
    return status


# External-owner deferred-init rows survive provider startup failures so Bridge
# and other external observers can read a durable verdict. Restart recovery
# scans those rows and converts ones stranded by a PREVIOUS cao-server process
# into interrupted_init failures. A retry of that scan after startup must not
# mistake a worker being initialized by THIS process for a crash survivor.
#
# The fence is set before an external-owner row is inserted (inside the same
# creation critical section) and is cleared only after its deferred-init task
# settles. A threading lock is used because row creation itself runs in
# asyncio.to_thread while recovery/task callbacks run on the event loop.
_active_deferred_init_external_owner_ids: set[str] = set()
_active_deferred_init_external_owner_lock = threading.RLock()


def _mark_deferred_init_external_owner_active(terminal_id: str) -> None:
    with _active_deferred_init_external_owner_lock:
        _active_deferred_init_external_owner_ids.add(terminal_id)


def _clear_deferred_init_external_owner_active(terminal_id: str) -> None:
    with _active_deferred_init_external_owner_lock:
        _active_deferred_init_external_owner_ids.discard(terminal_id)


def _is_deferred_init_external_owner_active(terminal_id: str) -> bool:
    with _active_deferred_init_external_owner_lock:
        return terminal_id in _active_deferred_init_external_owner_ids


# Kiro terminals whose initialize() and identity-marker write are running in THIS
# process (#1074). While a kiro_cli row still reads identity_verified=False, input
# to it is refused either way; this set only decides whether the refusal is
# transient (init still running here, so the inbox keeps the message pending) or
# permanent (init ended without the record). Added at the same pre-insert fence
# as the external-owner set above, for both the synchronous and the deferred
# path, and released after the marker write or whenever that init ends.
_identity_check_in_flight_ids: set[str] = set()
_identity_check_in_flight_lock = threading.RLock()


def _mark_identity_check_in_flight(terminal_id: str) -> None:
    with _identity_check_in_flight_lock:
        _identity_check_in_flight_ids.add(terminal_id)


def _clear_identity_check_in_flight(terminal_id: str) -> None:
    with _identity_check_in_flight_lock:
        _identity_check_in_flight_ids.discard(terminal_id)


def _is_identity_check_in_flight(terminal_id: str) -> bool:
    with _identity_check_in_flight_lock:
        return terminal_id in _identity_check_in_flight_ids


class _SyncInitWaiter:
    """Settles when a synchronous create's ``provider.initialize()`` finishes.

    Review on PR #773: an idempotent replay used to return the moment the key's
    terminal row existed, which a keyed synchronous create commits BEFORE it
    awaits ``provider.initialize()``. A caller recovering from its own client
    timeout therefore got the terminal back while the provider was still
    starting, and then sent input into it. The original request only ever
    returns a READY terminal, so a replay of it must not return anything
    earlier: it waits on this until the original initialization settles.
    """

    def __init__(self) -> None:
        self.settled = asyncio.Event()
        self.error: Optional[BaseException] = None

    def settle(self, error: Optional[BaseException] = None) -> None:
        if not self.settled.is_set():
            self.error = error
            self.settled.set()


# terminal_id -> waiter, only for keyed synchronous creates whose row is
# committed but whose initialization has not settled yet. create_terminal's
# finally block removes the entry once the create call exits; a replay that
# arrives afterwards sees either a ready terminal (success) or no row at all
# (failed create, rolled back).
_pending_sync_inits: Dict[str, _SyncInitWaiter] = {}

# True when the most recent create_terminal call in this context returned a
# terminal that an EARLIER call created (an idempotent replay or a lookup),
# so a caller that publishes "created" events can skip them for it.
_last_create_was_replay: ContextVar[bool] = ContextVar("_last_create_was_replay", default=False)


def last_create_was_replay() -> bool:
    """Whether the latest ``create_terminal`` here returned an existing terminal."""
    return _last_create_was_replay.get()


def inject_memory_context(
    first_message: str, terminal_id: str, frozen_memory: str | None = None
) -> str:
    """Prepend <cao-memory> context block to the first user message.

    Tracks which terminals have already been injected so that only the very
    first user message after init receives the memory block.

    Calls the configured memory backend, which returns a formatted
    <cao-memory>...</cao-memory> block (or empty string if no memories exist).
    Stateless — no file mutation, no backup/restore.

    ``frozen_memory`` is an OPTIONAL PRE-RESOLVED BLOCK (issue #583 FR-9). When it
    is not None the block is injected verbatim and MemoryService is never
    consulted, so a replayed workflow run sees the memory the ORIGINAL run
    recorded rather than whatever the store holds today. When it is None this
    function behaves exactly as it always has, which is what keeps every
    non-workflow terminal in CAO unaffected — and this module deliberately knows
    nothing about workflows: the parameter is named for its content, not its
    origin.
    """
    with _memory_injected_lock:
        if terminal_id in _memory_injected_terminals:
            return first_message
        _memory_injected_terminals.add(terminal_id)

    from cli_agent_orchestrator.services.memory_briefing import take_briefing_block
    from cli_agent_orchestrator.services.settings_service import is_memory_enabled

    briefing = take_briefing_block(terminal_id)
    if briefing and not is_memory_enabled():
        briefing = ""
    if briefing:
        return _inject_start_memory(first_message, terminal_id, frozen_memory, briefing)

    return _inject_start_memory(first_message, terminal_id, frozen_memory)


def _inject_start_memory(
    first_message: str, terminal_id: str, frozen_memory: str | None, briefing: str = ""
) -> str:

    if frozen_memory is not None:
        # "" is a SUPPLIED block, not an absent one: it means the original run
        # resolved no memory, so prepend nothing — and, crucially, do NOT fall
        # through to the live path. Deciding the arm on `is not None` while
        # deciding the prepend on truthiness is deliberate; collapsing the two
        # into one truthiness test is exactly how a run that legitimately froze
        # an empty block would pick up memories written after it, which is the
        # drift FR-9 exists to prevent.
        if not frozen_memory:
            return briefing + "\n\n" + first_message if briefing else first_message
        # The operator's kill switch binds this path too. Skipping MemoryService
        # would otherwise skip its is_memory_enabled() check, and a workflow run
        # would paste memory into the context of someone who turned memory off.
        # The cost is that a replay under a disabled switch differs from the
        # original run — acceptable because the manifest records that memory was
        # frozen, so the difference is explainable, whereas a bypassed control
        # would leave no trace at all. Imported lazily for the same
        # settings -> memory circular-import reason memory_service documents.
        from cli_agent_orchestrator.services.settings_service import is_memory_enabled

        if not is_memory_enabled():
            return first_message
        # No try/except here on purpose: string concatenation cannot fail on I/O,
        # so the only thing a guard could swallow is a programming error — and
        # swallowing it would silently downgrade a replay to live memory, which
        # is a wrong answer wearing a right answer's clothes.
        return (
            frozen_memory + "\n\n" + briefing + "\n\n" + first_message
            if briefing
            else frozen_memory + "\n\n" + first_message
        )

    try:
        from cli_agent_orchestrator.services.settings_service import (
            get_memory_injection_v2_settings,
        )

        v2 = get_memory_injection_v2_settings()["mode"] == "v2"
        if remote_memory_url():
            # The operator's local kill switch (#1071) is enforced inside
            # memory_context_for_terminal itself, which is the single choke
            # point shared by this call, the frozen-replay path, and the
            # three provider memory plugins — so there is nothing to check here.
            context = memory_context_for_terminal(
                terminal_id,
                task_description=first_message[:1000] if v2 else first_message[:200],
            )
        elif v2:
            context = MemoryService().get_memory_context_v2_for_terminal(
                terminal_id, first_message[:1000]
            )
        else:
            context = MemoryService().get_curated_memory_context(
                terminal_id,
                task_description=first_message[:200],
            )
        if context:
            return (
                context + "\n\n" + briefing + "\n\n" + first_message
                if briefing
                else context + "\n\n" + first_message
            )
    except Exception as e:
        logger.warning(f"Failed to inject memory context for terminal {terminal_id}: {e}")
    return briefing + "\n\n" + first_message if briefing else first_message


def _memory_start_prompt(skill_prompt: Optional[str], terminal_id: str) -> Optional[str]:
    """Add memory to an interactive provider's launch prompt exactly once.

    In v1 a configured context manager needs the real first task, so those
    terminals stay on ``inject_memory_context``. Interactive launches have no
    CAO-delivered first message; their provider start prompt is the only
    available injection seam for v2.
    """
    from cli_agent_orchestrator.services.settings_service import is_memory_enabled

    if not is_memory_enabled():
        return skill_prompt

    service = MemoryService()
    try:
        terminal_context = service._get_terminal_context(terminal_id)
        session_name = (terminal_context or {}).get("session_name")
        from cli_agent_orchestrator.services.settings_service import (
            get_memory_injection_v2_settings,
        )

        if (
            session_name
            and get_memory_injection_v2_settings()["mode"] != "v2"
            and service._find_context_manager_terminal(session_name)
        ):
            return skill_prompt
    except Exception as e:
        logger.warning(f"Failed to check memory manager for terminal {terminal_id}: {e}")

    with _memory_injected_lock:
        if terminal_id in _memory_injected_terminals:
            return skill_prompt

    try:
        context = memory_context_for_terminal(terminal_id)
    except Exception as e:
        # Leave the terminal unmarked so a later CAO-delivered first message
        # can retry through the established injection path.
        logger.warning(f"Failed to inject start memory for terminal {terminal_id}: {e}")
        return skill_prompt

    with _memory_injected_lock:
        _memory_injected_terminals.add(terminal_id)

    if not context:
        return skill_prompt
    return f"{context}\n\n{skill_prompt}" if skill_prompt else context


# ``get_output`` starts with one of these when it found no answer. The raw pane follows the line.
_NO_RESPONSE = "[NO RESPONSE"
_PARTIAL_RESPONSE = "[PARTIAL RESPONSE"
RAW_PANE_MARKERS = (_NO_RESPONSE, _PARTIAL_RESPONSE)


class OutputMode(str, Enum):
    """Output mode for terminal history retrieval.

    FULL: Returns complete terminal output (scrollback buffer)
    LAST: Returns only the last agent response (extracted by provider)
    """

    FULL = "full"
    LAST = "last"


# Providers that accept a runtime skill_prompt kwarg and append it to the
# system prompt at launch time.  Other providers deliver skills differently:
# Kiro (skill:// resources) and OpenCode (OPENCODE_CONFIG_DIR/skills symlink)
# discover skills natively; Copilot receives a baked catalog at install
# time.
RUNTIME_SKILL_PROMPT_PROVIDERS = {
    ProviderType.CLAUDE_CODE.value,
    ProviderType.CODEX.value,
    ProviderType.KIMI_CLI.value,
    ProviderType.QWEN_CLI.value,
    ProviderType.ANTIGRAVITY_CLI.value,
    ProviderType.OMP.value,
    ProviderType.GROK_CLI.value,
    ProviderType.MINIMAX_CODE.value,
    ProviderType.VIBE.value,
}

# Providers that cannot enforce a restricted tool policy natively: either the
# restriction is prompt-level text only, or (hermes, cursor_cli) nothing is
# passed at all and the provider auto-approves. Derived from the single table in
# utils/enforcement.py so this set, the launch gate and the docs agree.
SOFT_ENFORCEMENT_PROVIDERS = {
    provider for provider, level in PROVIDER_ENFORCEMENT.items() if level != NATIVE_ENFORCEMENT
}


def _resolve_working_directory(working_directory: Optional[str]) -> str:
    """Resolve launch cwd exactly as the tmux backend does before creation."""
    return resolve_and_validate_path(
        working_directory if working_directory is not None else os.getcwd(),
        allow_create=False,
        allow_file=False,
        description="Working directory",
    )


def _peer_terminal_ids_locked(session_name: str, terminal_id: str) -> Optional[List[str]]:
    """Other live rows in ``terminal_id``'s session incarnation. CALLER HOLDS the lock.

    A peer is any other terminal row registered under ``session_name`` in the
    CURRENT incarnation (the one the caller has already proven ``terminal_id``
    owns), except a retained deferred-init failure tombstone, whose runtime is
    already gone. Rows of an older incarnation of the same name are not peers:
    their backend session no longer exists. Returns None when the registry
    cannot be read, which the caller must treat as "there may be peers".
    """
    try:
        incarnation = get_session_incarnation(session_name)
        rows = list_terminals_by_session(session_name)
    except Exception:
        logger.exception(f"Rollback: could not list the terminals of {session_name}")
        return None
    return [
        str(row["id"])
        for row in rows
        if str(row["id"]) != terminal_id
        and row.get("session_incarnation_id") == incarnation
        and not row.get("deferred_init_failure")
    ]


def _roll_back_creator_window_keeping_peers_locked(
    session_name: str, window_name: str, peers: Optional[List[str]]
) -> None:
    """Remove only the failed creator's window; the session stays for its peers.

    CALLER HOLDS the lifecycle lock. The forwarded env stays with the session,
    which still serves later windows. If the backend reports the session gone
    after the window kill (tmux drops a session with its last window, e.g. when
    the only peer's pane had already exited), the env is cleared then, so a
    secret never outlives the session it was forwarded to.

    That decision uses ``session_exists_strict``, never the lenient probe: the
    lenient one turns a lookup error into "absent", which would drop a live
    session's env and leave its workers' later windows without it. A lookup
    that raises keeps the env. On tmux the strict check raises on a lookup
    error; on herdr it is the lenient check (``backends/base.py`` default), so
    there a failed ``workspace list`` still reads as absent. Best-effort, never
    raises.
    """
    logger.warning(
        "Rollback: session %s has other terminals (%s); removing only the failed "
        "creator's window %s and keeping the session (#1277)",
        session_name,
        ", ".join(peers) if peers else "the registry could not be read",
        window_name or "<unknown>",
    )
    if window_name:
        try:
            if not get_backend().kill_window(session_name, window_name):
                logger.warning(
                    f"Rollback: kill_window({session_name}:{window_name}) did not confirm "
                    "the kill; the window may still be live"
                )
        except Exception:
            logger.exception(f"Rollback: failed to kill window {session_name}:{window_name}")
    try:
        session_gone = not get_backend().session_exists_strict(session_name)
    except Exception:
        logger.exception(
            f"Rollback: could not check whether {session_name} still exists; "
            "keeping its forwarded env"
        )
        return
    if session_gone:
        try:
            clear_session_env(session_name)
        except Exception:
            logger.exception(f"Rollback: failed to clear session env for {session_name}")


def _session_known_gone_locked(session_name: str, kill_confirmed: bool) -> bool:
    """After a creator's ``kill_session``: is the session known to be gone?

    True for a confirmed kill, or when ``session_exists_strict`` finds it absent
    (a kill that reported False because the session was reaped in between). A
    lookup that raises answers False: an unknown session may still hold a live
    peer. CALLER HOLDS the lock. Never raises.
    """
    if kill_confirmed:
        return True
    try:
        return not get_backend().session_exists_strict(session_name)
    except Exception:
        logger.exception(
            f"Rollback: could not confirm {session_name} is gone; leaving its rows alone"
        )
        return False


def _delete_rows_killed_with_session_locked(session_name: str, terminal_id: str) -> None:
    """Record the rows a creator's ``kill_session`` took with it. CALLER HOLDS the lock.

    The creator's rollback kills the whole session only after
    ``_peer_terminal_ids_locked`` found no other row in it, so normally there is
    nothing here. A row that is here anyway joined after that check without this
    process's lifecycle lock (the cross-process gap documented on
    ``list_terminals_by_session``), and its pane is now gone with the session.
    Delete it with ``end_reason="creator_rollback"`` so its launch record names
    the cause, instead of leaving it for herdr's ``workspace.closed`` to stamp
    ``pane_closed`` or a sweep to stamp ``stale_cleanup``. The failed creator's
    own row is left to the caller, which deletes it as ``launch_failed``.
    The caller runs this only once the session is known to be gone (a confirmed
    kill, or a strict lookup that finds it absent): with the kill unconfirmed
    the peer may still be alive, and deleting its row would orphan it from CAO.
    Best-effort, never raises.
    """
    peers = _peer_terminal_ids_locked(session_name, terminal_id)
    for peer_id in peers or ():
        logger.warning(
            "Rollback: terminal %s joined %s after the peer check and was killed with "
            "the session; recording end_reason=creator_rollback",
            peer_id,
            session_name,
        )
        try:
            db_delete_terminal(peer_id, end_reason="creator_rollback")
        except Exception:
            logger.exception(f"Rollback: failed to delete killed peer row {peer_id}")


def _roll_back_backend_create_locked(
    session_name: str,
    window_name: str,
    *,
    created_session: bool,
    terminal_id: Optional[str] = None,
) -> None:
    """Undo the backend resource a create just made. CALLER MUST HOLD the
    lifecycle lock for ``session_name``.

    Used by ``create_terminal``'s locked critical section so a failure between
    the backend create and the registry write cannot leave a live tmux
    session/window with no row. Both branches matter and they are NOT the same
    teardown:

    * ``created_session=True`` -- this call created the whole session, so kill the
      session and drop any forwarded env stashed for the name, so secrets don't
      linger in memory or bleed into a future reuse of the name. EXCEPT when
      other terminals have joined the session since (#1277): a supervisor's pane
      is live during its own provider init and can ``assign`` workers into its
      session, so when ``terminal_id`` (the failed creator's committed row) is
      given and other rows share its incarnation, only the creator's window goes
      (``_roll_back_creator_window_keeping_peers_locked``), for the same reason as
      the window arm below. Killing the session there destroyed working peers.
      With no ``terminal_id`` (the in-closure rollback, before the row exists, in
      the same locked section that created the session) there can be no peers.
    * ``created_session=False`` -- this call only added a WINDOW to a session that
      already existed (``new_session=False``: every MCP spawn/assign-into-an-
      existing-session call). Kill ONLY that window, so the pre-existing session
      and its other terminals are left alone. Note this is not a guarantee that
      the session survives: tmux drops a session when its last window dies, and
      the peer window that made the session non-empty at the `session_exists`
      check can be reaped by its own process exiting before this rollback runs --
      the lifecycle lock serializes CAO's transitions, not a pane's exit. In that
      race the session collapses and the peer's registry row is left pointing at
      a dead session. Killing the whole session instead would be strictly worse
      (it would destroy peers that ARE alive, which is the common case), so this
      stays window-scoped; the residual race is the same one the outer `except`
      path already carries and is tracked separately.

    Best-effort and never raises: it runs while an exception is already in
    flight, and that original failure is the one the caller must see.
    """
    if created_session and terminal_id is not None:
        peers = _peer_terminal_ids_locked(session_name, terminal_id)
        if peers is None or peers:
            # An unreadable registry counts as "there may be peers": killing
            # live work is the irreversible mistake, an empty session is not.
            _roll_back_creator_window_keeping_peers_locked(session_name, window_name, peers)
            return
    if created_session:
        # `finally`, not a following statement: the env mapping must be dropped
        # however the kill turns out -- including when it raises a BaseException
        # (KeyboardInterrupt/SystemExit), which `except Exception` does not catch.
        # Sequencing these as two independent try blocks skipped the clear on
        # exactly that path, leaving a forwarded secret in the process-global map
        # keyed to a session name that is gone and may later be reused.
        # `finally` still lets a BaseException propagate, which is what we want:
        # a Ctrl-C must not be swallowed here.
        kill_confirmed = False
        try:
            kill_confirmed = bool(get_backend().kill_session(session_name))
            if not kill_confirmed:
                # Falsy means the backend could not confirm the kill (or found
                # nothing to kill). Either way the name may still be live, so say
                # so -- a silent branch here is how an orphan goes unnoticed.
                logger.warning(
                    f"Rollback: kill_session({session_name}) did not confirm the kill; "
                    "the session may still be live"
                )
        except Exception:
            logger.exception(f"Rollback: failed to kill session {session_name}")
        finally:
            try:
                clear_session_env(session_name)
            except Exception:
                logger.exception(f"Rollback: failed to clear session env for {session_name}")
        if terminal_id is not None and _session_known_gone_locked(session_name, kill_confirmed):
            _delete_rows_killed_with_session_locked(session_name, terminal_id)
    else:
        try:
            if not get_backend().kill_window(session_name, window_name):
                logger.warning(
                    f"Rollback: kill_window({session_name}:{window_name}) did not confirm "
                    "the kill; the window may still be live"
                )
        except Exception:
            logger.exception(f"Rollback: failed to kill window {session_name}:{window_name}")


def _clear_stale_session_state(session_name: str) -> None:
    """Drop every piece of name-keyed state a prior incarnation may have left behind.

    Called from the locked ``new_session`` branch of the create, once the
    duplicate-session check has proved the name is free. tmux session names are
    reusable labels, and CAO keeps state outside tmux keyed by exactly that
    label, so anything not wiped here is silently inherited by the new session.

    Two stores today:

    - the forwarded-env mapping (issue #248), so a no-env relaunch cannot
      inherit a prior ``cao launch --env``;
    - the display label (#724; haofeif, PR #1036 review, P3-2). Only
      ``delete_session`` and an explicit ``POST /sessions/{name}/label`` with an
      empty label used to remove it, and plenty of ways to end a session skip
      ``delete_session`` entirely: ``delete_terminal`` killing the last window,
      a flow run recycling its session, the herdr reconcile killing an empty
      workspace, or the tmux server / host restarting. The label then sat in
      settings.json and the next same-name session showed it in the dashboard
      and in ``GET /sessions``.

    Deliberately one function rather than two call sites: the defect was that a
    name-keyed store got added without this branch learning about it, so the
    next one goes here and is cleared for free.

    An unreadable settings.json is a warning, not a failed create: nothing was
    written, nothing was lost (the label is inside the file nobody can read),
    and refusing to launch a session over it would be a worse outcome than
    showing a stale alias. Same judgement ``delete_session`` makes (plauzy,
    #724 review, item 4).
    """
    clear_session_env(session_name)
    try:
        set_session_label(session_name, "")
    except SettingsUnreadableError as e:
        logger.warning(f"Not clearing a stale label for {session_name}: {e}")


def _still_owns_incarnation(session_name: str, terminal_id: Optional[str]) -> bool:
    """Under the lifecycle lock: does this row still own the current incarnation?

    Failed-init tombstones and deferred provider-cleanup rows can outlive the
    session they belong to. A surviving row and matching reusable name alone
    therefore do not prove ownership: its durable incarnation must still match
    the current pointer. Both are published atomically by the create transaction.
    Only legacy rows with no incarnation and no current pointer use the older
    row-existence witness. Callers must hold the lifecycle lock through rollback.
    """
    row = get_terminal_metadata(terminal_id) if terminal_id else None
    if row is None or row.get("tmux_session") != session_name:
        logger.warning(
            f"Rollback: terminal {terminal_id} is no longer registered under "
            f"{session_name}; another lifecycle operation owns that name now, so "
            f"the backend session is left alone"
        )
        return False
    row_incarnation = row.get("session_incarnation_id")
    current_incarnation = get_session_incarnation(session_name)
    if row_incarnation != current_incarnation:
        logger.warning(
            "Rollback: terminal %s no longer owns the current incarnation of %s; "
            "leaving the backend session and forwarded env alone",
            terminal_id,
            session_name,
        )
        return False
    return True


def _roll_back_cancelled_create(
    session_name: str,
    terminal_id: str,
    window_name: str,
    *,
    created_session: bool,
    launch_uid: Optional[str] = None,
) -> None:
    """Undo a create whose awaiter was cancelled AFTER the worker succeeded.

    Runs on a worker thread. Unlike the in-closure rollback this must
    REACQUIRE the lifecycle lock: the worker released it when it returned, and
    an unlocked late kill could destroy a NEW incarnation of the name that
    another caller legitimately built in between — the same
    never-observable-half-built argument the closure's docstring makes. The
    lock serializes lifecycle operations; it does not say whose incarnation is
    under the name once acquired, so the row is checked as well: a
    ``delete_session`` plus a fresh create of the same name can both complete
    between the worker's commit and this compensation, and killing by name
    then would destroy the replacement and clear its forwarded env. Under the
    lock, kill the session/window only if this call's row still belongs to the
    current incarnation.

    The worker also registered this terminal's FIFO reader and provider before
    it returned (#1458 moved that registration inside the locked section), so
    those are undone too, in ``_roll_back_failed_create``'s order: reader and
    status buffer first, then the backend, then the provider. The row is then
    dropped, because no deferred-init task has been started and a retained
    pending row would be an UNKNOWN terminal nobody can finish initializing,
    UNLESS a cleanup is incomplete: the provider deferred it, or ``stop_reader``
    returned ``False`` (its reader thread is still alive or its FIFO is still on
    disk, and fifo_manager keeps it tracked for a retry). Then the row is the
    only retry handle and is kept, as ``dismantle_terminal_runtime`` keeps it.
    For both, only an explicit ``False`` counts: a raised error does not keep
    the row (the provider's error is logged; the reader's is ignored).

    Best-effort like its sibling: the cancellation is already propagating and
    is what the caller must see.
    """
    reader_complete = True
    try:
        reader_complete = fifo_manager.stop_reader(terminal_id) is not False
    except Exception:
        pass  # Ignore cleanup errors
    try:
        status_monitor.clear_terminal(terminal_id)
    except Exception:
        pass  # Ignore cleanup errors
    with session_lifecycle_lock(session_name):
        if _still_owns_incarnation(session_name, terminal_id):
            _roll_back_backend_create_locked(
                session_name,
                window_name,
                created_session=created_session,
                terminal_id=terminal_id,
            )
        # Under the lock, as ``delete_session`` releases a provider: only this
        # call's own registration is touched, keyed by its terminal id.
        try:
            cleanup_complete = provider_manager.cleanup_provider(terminal_id) is not False
        except Exception:
            cleanup_complete = True
        # Also when the row is kept below: this launch never started.
        _finalize_launch_best_effort(terminal_id, end_reason="launch_failed", launch_uid=launch_uid)
        if not cleanup_complete:
            logger.warning(
                "Cancelled-create rollback deferred provider cleanup for %s; "
                "retaining terminal metadata for retry",
                terminal_id,
            )
            return
        if not reader_complete:
            logger.warning(
                "Cancelled-create rollback could not stop the FIFO reader for %s; "
                "retaining terminal metadata for retry",
                terminal_id,
            )
            return
        try:
            db_delete_terminal(terminal_id, end_reason="launch_failed", launch_uid=launch_uid)
        except Exception:
            logger.exception(
                f"Rollback: failed to delete registry row {terminal_id} " "after a cancelled create"
            )


def _roll_back_backend_create_if_still_ours(
    session_name: str,
    window_name: Optional[str],
    terminal_id: Optional[str],
    *,
    created_session: bool,
) -> None:
    """Undo a create that failed AFTER the locked transaction committed.

    Provider initialisation and the rest of ``create_terminal`` run
    after the lifecycle lock was released, so by the time their failure reaches
    the outer handler another caller may have torn the name down and rebuilt it
    (``delete_session`` then a fresh ``new_session=True`` create, or the reverse
    order of the same pair). An unlocked ``kill_session(session_name)`` there
    destroyed that newer incarnation and left its registry row pointing at
    nothing.

    Reacquire the lock, then use this call's own registry row as the ownership
    witness (``_still_owns_incarnation``). If the row is gone or belongs to an
    older incarnation, the backend session and forwarded env are left alone.
    Otherwise the existing locked rollback runs exactly as before. The caller
    separately releases this terminal's provider and row, retaining its retry
    handle if provider cleanup is deferred.

    Synchronous, and it blocks on a ``threading.Lock``: the async caller runs it
    through ``asyncio.to_thread`` so a same-name teardown holding the lock
    parks this thread, not the API event loop.
    """
    with session_lifecycle_lock(session_name):
        if not _still_owns_incarnation(session_name, terminal_id):
            return
        _roll_back_backend_create_locked(
            session_name,
            window_name or "",
            created_session=created_session,
            terminal_id=terminal_id,
        )


async def _finish_and_roll_back_cancelled_create(
    create_worker: "asyncio.Task[Tuple[str, bool, bool]]",
    session_name: str,
    terminal_id: str,
    launch_uid: str,
) -> None:
    """Await the un-cancellable create worker, then compensate its outcome.

    If the worker RAISED, its locked closure already rolled the backend
    resource back and never wrote the row — nothing to do. If it RETURNED, it
    built a session/window and committed a row that no caller will ever hear
    about; roll both back under the lifecycle lock.
    """
    try:
        window_name, session_created, _ = await create_worker
    except BaseException:
        return
    await asyncio.to_thread(
        _roll_back_cancelled_create,
        session_name,
        terminal_id,
        window_name,
        created_session=session_created,
        launch_uid=launch_uid,
    )


def _roll_back_failed_create(
    terminal_id: Optional[str],
    session_name: Optional[str],
    window_name: Optional[str],
    *,
    session_created: bool,
    window_created: bool,
    worktree_repo_root: Optional[str],
    launch_uid: Optional[str] = None,
) -> None:
    """Undo everything a failed ``create_terminal`` built, in dependency order.

    One synchronous, best-effort function: every step is guarded so a failure
    in one never skips the ones after it, and the caller runs the whole thing
    on a single worker thread through ``_await_uncancellable``, so neither the
    lifecycle lock (a ``threading.Lock`` a same-name teardown may be holding)
    nor a cancellation of the create request can leave it half done. The order
    is the one the steps depend on:

    1. FIFO reader and status monitor -- stop consuming the pane's output.
    2. Backend session or window -- locked and ownership-checked
       (``_roll_back_backend_create_if_still_ours``); the helper also drops the
       forwarded env for a session it kills. The window arm exists for
       harness-control#186: a window added to an ALREADY-EXISTING session
       (``new_session=False``, every MCP spawn/assign-into-existing-session
       call) has no session-level teardown to fall back on, and without it a
       provider init timeout rolled back the row and stopped the reader but
       left the pane running, invisible to list/tree, forever. The session arm
       kills the session only when no other terminal has joined it (#1277);
       otherwise it removes just this terminal's window, so workers a
       supervisor assigned during its own init keep running.
    3. Provider -- AFTER the process-owning session/window is stopped, because
       a provider releasing private on-disk state must not race a process
       still writing it (Grok's updater can still be writing ``$GROK_HOME``
       while its initialization fails; its cleanup verifies no such process
       remains).
    4. Registry row -- unless the provider deferred its cleanup (an explicit
       ``False`` from ``cleanup_provider``), in which case the row is the only
       retry handle and is retained so the failed terminal stays discoverable
       and its deletion retryable rather than leaking credentials/config.
       Idempotent (``DELETE ... WHERE id = ?``), a no-op when the failure
       happened before the row was written.
    5. Worktree -- a worktree created before a later step failed would
       otherwise survive as an orphan worktree + branch with no CAO-side
       record pointing at it.
    """
    if terminal_id is not None:
        _clear_deferred_init_external_owner_active(terminal_id)
        _clear_identity_check_in_flight(terminal_id)
        try:
            fifo_manager.stop_reader(terminal_id)
        except Exception:
            pass  # Ignore cleanup errors
        try:
            status_monitor.clear_terminal(terminal_id)
        except Exception:
            pass  # Ignore cleanup errors
    if session_created and session_name:
        try:
            _roll_back_backend_create_if_still_ours(
                session_name, window_name, terminal_id, created_session=True
            )
        except Exception:
            logger.exception(f"Rollback: locked session rollback failed for {session_name}")
    elif window_created and session_name and window_name:
        try:
            _roll_back_backend_create_if_still_ours(
                session_name, window_name, terminal_id, created_session=False
            )
        except Exception:
            logger.exception(
                f"Rollback: locked window rollback failed for {session_name}:{window_name}"
            )
    cleanup_complete = True
    try:
        if terminal_id is not None:
            cleanup_complete = provider_manager.cleanup_provider(terminal_id) is not False
    except Exception:
        # Preserve the existing rollback contract for an unexpected
        # provider-manager failure. Only an explicit False is a Grok
        # cleanup deferral with enough information to retry safely.
        cleanup_complete = True
    if cleanup_complete:
        if terminal_id is not None:
            ephemeral_service.release(terminal_id, "launch_failed")
        try:
            if terminal_id is not None:
                db_delete_terminal(terminal_id, end_reason="launch_failed", launch_uid=launch_uid)
        except Exception:
            pass  # Ignore cleanup errors
    elif terminal_id is not None:
        logger.warning(
            "Create rollback deferred Grok cleanup for %s; retaining terminal metadata for retry",
            terminal_id,
        )
        _finalize_launch_best_effort(terminal_id, end_reason="launch_failed", launch_uid=launch_uid)
    if worktree_repo_root is not None and terminal_id is not None:
        try:
            worktree_service.remove_worktree(worktree_repo_root, terminal_id)
        except Exception:
            # Best-effort like every step above; the create's own error is
            # what the caller must see, not a failed worktree removal.
            logger.exception(
                f"Rollback: worktree removal failed for {terminal_id} under {worktree_repo_root}"
            )


async def _await_uncancellable(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> None:
    """Run blocking cleanup ``fn`` on a worker thread and see it through to the end.

    A cancellation of the awaiting task while ``fn`` runs (or waits on a lock)
    does not interrupt it: the thread is shielded, the wait resumes, and the
    cancellation is re-raised only once ``fn`` has returned, so the caller
    still observes it but never before the cleanup is durable. Repeat
    cancellations are absorbed the same way. An exception from ``fn`` is
    logged and swallowed: cleanup is best-effort and must not replace the
    error the caller is about to raise.

    The thread is driven through ``loop.run_in_executor`` directly, not
    ``asyncio.to_thread`` wrapped in a Task, on purpose. Whole-runner shutdown
    (``asyncio.run``'s ``_cancel_all_tasks``, uvicorn's equivalent) cancels
    every *Task* on the loop; a Task standing in for the thread would then be
    cancelled itself, ``await shield(job)`` would raise on every iteration
    without ever yielding, and shutdown would spin here forever after the
    thread had long finished. An executor Future is not a Task, so shutdown
    cancels only this awaiting coroutine, which keeps waiting for the thread
    and then re-raises. And should the Future itself ever be cancelled or
    finish behind our back, ``job.done()`` ends the loop instead of retrying
    a settled awaitable.
    """
    loop = asyncio.get_running_loop()
    job: "asyncio.Future[Any]" = loop.run_in_executor(None, functools.partial(fn, *args, **kwargs))
    cancelled: Optional[asyncio.CancelledError] = None
    while True:
        try:
            await asyncio.shield(job)
            break
        except asyncio.CancelledError as exc:
            if cancelled is None:
                cancelled = exc
            if job.done():
                # The job itself was cancelled or completed between iterations:
                # nothing left to wait for. Retrying a settled awaitable would
                # raise immediately every time and never yield to the loop.
                break
            # Otherwise the caller was cancelled while the thread still runs:
            # keep waiting for it.
        except Exception:
            logger.exception("Rollback: failed-create cleanup raised")
            break
    if cancelled is not None:
        raise cancelled


# ``allowed_tools=None`` and ``allowed_tools=[]`` are DIFFERENT requests --
# ``None`` resolves the tool set from the agent profile while ``[]`` is an
# explicit empty set that is not resolved (see the ``allowed_tools is None``
# branch in ``create_terminal``) -- so they must not hash alike. These two
# markers keep them apart by construction: an explicit list always starts with
# ``_FP_TOOLS_SET``, so no list, not even one whose sole member is the unset
# marker's own text, can produce the unset encoding.
_FP_TOOLS_UNSET = "-"
_FP_TOOLS_SET = "+"


def _fingerprint_component(value: str) -> str:
    """Length-prefix one fingerprint component so it cannot forge a boundary.

    Review on PR #634. A separator alone is not enough when the
    values are caller-controlled, and these are: ``allowed_tools`` arrives as a
    query-param string split on ``","`` (``api/main.py``), and the scalar
    fields are query params too, so a caller can embed the separator byte
    itself via percent-encoding. Length-prefixing makes every component
    self-delimiting, which kills the whole class in one place rather than
    per-field: ``["a\x1fb"]`` can no longer serialise like ``["a", "b"]``, and
    a ``NUL`` inside ``model`` can no longer forge the field boundary.
    """
    return f"{len(value)}:{value}"


def _request_fingerprint(
    provider: Optional[str],
    agent_profile: Optional[str],
    session_name: Optional[str],
    working_directory: Optional[str],
    caller_id: Optional[str],
    model: Optional[str],
    use_worktree: bool,
    engine: Optional[KiroEngine | str],
    allowed_tools: Optional[List[str]],
    env_vars: Optional[Dict[str, str]],
    resume_session_id: Optional[str],
    initial_message: Optional[str],
    initial_message_orchestration_type: Optional[OrchestrationType],
    claim_id: Optional[str] = None,
    description: Optional[str] = None,
    caller_ceiling: Optional[List[str]] = None,
    delegating_terminal_id: Optional[str] = None,
    inject_memory_at_start: bool = False,
    memory_pack: Optional[dict[str, Any]] = None,
    stop_hook_workplace: Optional[str] = None,
) -> str:
    """Fingerprint the create-terminal request an idempotency key stands for.

    ``caller_ceiling`` (a remote caller's asserted delegation ceiling, see
    ``create_terminal``) and ``delegating_terminal_id`` (the terminal whose
    recorded ceiling bounds the create when no ``caller_id`` names it: workflow
    steps, the memory sidecar) are appended ONLY when supplied, like
    ``claim_id``, so every request that does not carry them keeps the digest it
    had before the fields existed. Both are hashed because each decides the
    created terminal's recorded ceiling, i.e. a privilege, exactly as
    ``allowed_tools`` does: two keyed creates that differ only in the bounding
    terminal must not resolve to the first one's terminal.

    Review on PR #634, issue #616. A later call presenting the same key is a
    RETRY only if its fingerprint matches. Since issue #944 the fingerprint is
    part of the stored key itself (``_scoped_idempotency_key``), so a call with
    the same key but a different fingerprint never sees the first call's
    mapping at all: it lands in its own, empty slot.

    REQUESTED values, not resolved ones, and that is load-bearing. The key
    check runs before ``create_terminal`` resolves the working directory,
    provider fallback or Kiro engine, so resolved values do not exist yet;
    computing them in order to compare would perform the very work the key
    exists to skip. A genuine retry re-sends the same REQUEST, so
    requested-vs-requested is the comparison that matches, and fingerprinting
    resolved values would spuriously conflict a legitimate retry issued from
    a different process cwd (whose ``working_directory=None`` resolves
    differently) -- a lost replay (a second worker) on the exact case this
    feature serves.

    ``caller_id`` is one of the fields, which is what makes a CROSS-CALLER
    collision a mismatch rather than a silent hand-off of someone else's
    worker: two supervisors reusing ``job-1`` fingerprint differently, so each
    gets its own terminal under its own scoped key (issue #944). See the
    accepted residuals in ``create_terminal``'s docstring for the one case this
    cannot separate.

    ``env_vars`` and ``resume_session_id`` are hashed for the same reason, and
    ``env_vars`` has the sharpest precedent of any field here: ``RunStepRequest``
    refuses ``env_vars`` together with ``reuse_terminal_id`` outright, because
    "a silently dropped RUN_ID/GENERATION fence token is the quiet identity
    failure NFR-SEC-4 exists to prevent". Unhashed, this function reproduced
    exactly that -- a caller asking for one workflow run received a terminal
    launched with ANOTHER run's fence tokens, silently.

    ``allowed_tools`` AND ``engine`` ARE BOTH HASHED, and leaving either out
    was a live privilege-escalation hole rather than a matter of taste
    (review on PR #634). Both are persisted COLUMNS on
    the ``terminals`` table (``database.py:43,46``), i.e. launch-time terminal
    identity, and ``POST /sessions/{name}/terminals`` accepts either one in the
    SAME call as ``idempotency_key``. Unhashed, a second call reusing a key
    with a WIDER ``allowed_tools`` was handed the first call's narrow terminal
    -- and in the other order, a caller asking for a narrow tool set received a
    terminal holding ``execute_bash`` it never requested. ``allowed_tools`` is
    baked in at launch, not re-evaluated per message, so that wrong policy is
    PERMANENT for the terminal's life. Unhashed ``engine`` additionally let a
    key hit skip the Kiro engine validation the same request would otherwise
    have been rejected by (see ``create_terminal``'s docstring).

    This is also the contract two other reuse paths in this repo already hold
    us to: ``agent_step._validate_reused_terminal`` RAISES on an engine
    mismatch, and ``api/main.py`` rejects ``env_vars`` with
    ``reuse_terminal_id`` outright. ``step_fingerprint`` -- the other
    fingerprint in this codebase -- hashes ``allowed_tools`` sorted (BR-4) and
    says of ``engine`` that "it stays unconditionally hashed ... it is the
    single easiest thing to get wrong here."

    SERIALIZATION, following ``step_fingerprint``'s discipline:

    - ``allowed_tools`` members are SORTED but NOT de-duplicated, because
      ``["a","b"]`` and ``["b","a"]`` grant identical capability -- order
      sensitivity would manufacture a false conflict for a caller who merely
      reordered a comma list -- while ``["a","a"]`` differs from ``["a"]`` and
      collapsing it would hide a real difference.
    - EVERY component is LENGTH-PREFIXED by ``_fingerprint_component``, not
      merely separated. The values are caller-controlled, so a separator alone
      is forgeable; see that helper for the concrete collisions it prevents.
    - ``None`` and ``[]`` hash DIFFERENTLY (``_FP_TOOLS_UNSET`` versus
      ``_FP_TOOLS_SET``). They are genuinely different requests: ``None`` means
      "resolve the tool policy from the agent profile" while ``[]`` is an
      explicit empty set that is NOT resolved (see the ``allowed_tools is
      None`` branch below), so collapsing them would let one caller be served
      the other's privilege set. Note ``[]`` is NOT reachable over HTTP -- both
      endpoints parse ``allowed_tools.split(",") if allowed_tools else None``,
      so an empty query value arrives as ``None`` -- but it IS reachable from
      the in-process callers (session, flow and step services), which is why
      the distinction is kept rather than simplified away.
    - ``env_vars`` is a MAPPING, so it sorts by key (declaration order is not
      a difference) and length-prefixes key AND value, which no
      single-axis scheme would do. Unlike ``allowed_tools``, ``None`` and
      ``{}`` deliberately SHARE an encoding: every use in ``create_terminal``
      collapses them already (``env_vars or {}``, ``if env_vars:``), so they
      cannot yield materially different terminals. Same-shaped question as
      ``allowed_tools``, opposite verified answer -- which is why the resolver
      has to be read rather than the pattern matched.
    - ``engine`` normalises through ``canonical_kiro_engine`` because the
      parameter accepts the enum OR a plain string -- ``api/main.py`` forwards
      a query string while ``parse_kiro_engine`` returns the member, and the
      same logical request arriving by those two routes must produce ONE digest
      or a legitimate retry misses its replay. The ``kas`` alias canonicalises to ``v3`` for
      the same reason: a retry spelled ``kas`` and one spelled ``v3`` are one
      request (#1167).

    sha256 hexdigest rather than the joined text: the column stays a bounded
    64 chars regardless of path length, and filesystem paths and profile names
    are not left sitting in the database in cleartext. ``None`` normalises to
    ``""`` for the scalar fields, and the field ORDER is fixed by this function
    -- it is the only writer and the only reader, so the digest never has to be
    stable across versions, only within one.
    """
    if allowed_tools is None:
        tools = _FP_TOOLS_UNSET
    else:
        tools = _FP_TOOLS_SET + "".join(
            _fingerprint_component(tool) for tool in sorted(allowed_tools)
        )

    # Normalised WITHOUT `parse_kiro_engine`, and the reason is purity rather
    # than any particular status code: `parse_kiro_engine` VALIDATES, so calling
    # it here would make digest computation a validation site. A fingerprint
    # helper has one job -- map a request to a stable string -- and must not
    # decide whether that request is acceptable; the engine is validated below,
    # on the path that owns that decision. An invalid engine simply hashes as
    # itself and mismatches, which is all this function needs to be correct.
    # `canonical_kiro_engine` is the pure half: it maps the `kas` alias to `v3`
    # and leaves every other string as it is, so it validates nothing.
    # `KiroEngine` is a `str` Enum so joining a member happens to work, but
    # `.value` is the documented contract (`step_fingerprint`: "a KiroEngine
    # member's repr is not stable across versions") and an explicit branch
    # cannot be broken by a later switch to a non-str Enum. `str()` runs only on
    # the non-member path, so the unsafe `str(KiroEngine.V2) == "KiroEngine.V2"`
    # form is unreachable.
    if engine is None:
        engine_value = ""
    elif isinstance(engine, KiroEngine):
        engine_value = engine.value
    else:
        engine_value = canonical_kiro_engine(str(engine)) or ""

    # `None` and `{}` share one encoding, and that is VERIFIED rather than
    # assumed -- the opposite answer to `allowed_tools` above. Every use of
    # `env_vars` in `create_terminal` collapses them (`env_vars or {}` when
    # merging session env, and `if env_vars:` before persisting), so both mean
    # "no extra environment" and no caller can be served a materially different
    # terminal by the distinction. Sorted by key so declaration order cannot
    # manufacture a false conflict, with key AND value each length-prefixed so
    # no pair can forge a boundary.
    env = "".join(
        _fingerprint_component(key) + _fingerprint_component(value)
        for key, value in sorted((env_vars or {}).items())
    )

    # The DELIVERED TASK is part of the request identity, and leaving it out was
    # a silent-drop bug rather than a matter of taste (review on PR #634).
    # `create_terminal` itself delivers `initial_message` -- it schedules the
    # deferred init that sends it -- so a key hit returns EARLY, above that
    # scheduling. Unhashed, seeding a key for task A and retrying the otherwise
    # identical request with task B handed back A's terminal and discarded B
    # entirely: no conflict, no delivery, no log line. Hashed, that second call
    # is a different request with its own terminal (issue #944), which is what
    # both the endpoint's "exact request" contract and the CLI's own help text
    # already promise: a key replays only the exact request that claimed it.
    #
    # The orchestration type rides along because it selects HOW the message is
    # delivered, so the same text under a different type is a different
    # operation. `OrchestrationType` is normalised via `.value` for the reason
    # `engine` is: the enum member's repr is not stable across versions.
    #
    # Note this does NOT change the handoff CLI path, where the message is sent
    # AFTER creation by `_send_direct_input_handoff`/`_run_step_and_build_result_sync`
    # rather than passed here -- `initial_message` is None on both attempts, so
    # a handoff retry still reuses its worker. That asymmetry is the honest one:
    # these endpoints own delivery and can therefore distinguish on it; the handoff
    # path does not, and deduplicating ITS submission needs the durable run
    # record tracked separately (#715), not this fingerprint.
    if initial_message_orchestration_type is None:
        orchestration_value = ""
    elif isinstance(initial_message_orchestration_type, OrchestrationType):
        orchestration_value = initial_message_orchestration_type.value
    else:
        orchestration_value = str(initial_message_orchestration_type)

    parts = [
        provider or "",
        agent_profile or "",
        session_name or "",
        working_directory or "",
        caller_id or "",
        model or "",
        "1" if use_worktree else "0",
        engine_value,
        tools,
        env,
        resume_session_id or "",
        initial_message or "",
        orchestration_value,
    ]
    if description is not None:
        parts.extend(["description", description])
    if claim_id is not None:
        parts.append(claim_id)
    if caller_ceiling is not None:
        parts.append(
            _FP_TOOLS_SET + "".join(_fingerprint_component(t) for t in sorted(caller_ceiling))
        )
    if delegating_terminal_id is not None:
        parts.extend(["delegating_terminal_id", delegating_terminal_id])
    if inject_memory_at_start:
        parts.extend(["inject_memory_at_start", "1"])
    if memory_pack is not None:
        parts.extend(["memory_pack", json.dumps(memory_pack, sort_keys=True)])
    if stop_hook_workplace is not None:
        parts.extend(["stop_hook_workplace", stop_hook_workplace])
    return hashlib.sha256(
        "\x00".join(_fingerprint_component(part) for part in parts).encode("utf-8")
    ).hexdigest()


def _scoped_idempotency_key(idempotency_key: str, request_fingerprint: str) -> str:
    """Return the storage key for ``idempotency_key`` under ``request_fingerprint``.

    Issue #944. The caller's key alone used to be the stored key, and a create
    whose fingerprint differed from the stored one was refused with 409 while an
    unused key answered 404 (``lookup_only``) or 201 (keyed create). The
    difference told any WRITE-scoped caller whether some other request had
    claimed a key, without allocating anything. Scoping the stored key by the
    fingerprint removes the signal at its source: a mismatched request finds no
    mapping, exactly as for an unused key. A keyed create then creates its own
    terminal (idempotent for its own retries), and a ``lookup_only`` answers 404.

    The fingerprint is a fixed-width sha256 hexdigest and comes FIRST, so the
    caller-controlled key cannot forge the boundary between the two parts.
    """
    return f"{request_fingerprint}:{idempotency_key}"


# A single 32-bit draw is already unlikely to repeat; ten fresh draws after a
# collision are effectively conclusive. The cap matters for a broken generator
# (or a test double pinned to one value): fail with a clear error instead of
# spinning, and before any backend resource is allocated against the id.
_TERMINAL_ID_ALLOCATION_ATTEMPTS = 10


def _allocate_terminal_id() -> str:
    """Draw a terminal id no live terminal or retained record still references.

    ``generate_terminal_id`` alone is not enough (issue #1088): an id is only
    unique among CURRENT registry rows, and both idempotency mappings and
    inbox messages outlive a deleted terminal by ``RETENTION_DAYS``. Reusing
    one of those ids misroutes a retry or a queued message into the new
    terminal, so redraw before any resource is keyed off it.
    """
    for _ in range(_TERMINAL_ID_ALLOCATION_ATTEMPTS):
        candidate = generate_terminal_id()
        if not terminal_id_in_use(candidate):
            return candidate
        logger.warning(
            "Terminal id %s is still referenced by a live or retained record; redrawing",
            candidate,
        )
    raise RuntimeError(
        "Could not allocate a terminal id after "
        f"{_TERMINAL_ID_ALLOCATION_ATTEMPTS} attempts; the generator keeps returning "
        "ids that live terminals, idempotency mappings, or inbox messages still reference"
    )


@dataclass
class _EphemeralLaunchState:
    """What the create body bound, for the caller's compensation."""

    bound_terminal_id: Optional[str] = None
    # A prepared per-launch Kiro home no provider owns yet (#1167 Phase 2).
    kiro_home: Optional[KiroLaunchHome] = None


def _ephemeral_kiro_refusal(
    agent_profile: str, caller_id: Optional[str], error: KiroV3Refusal
) -> "ephemeral_service.EphemeralPolicyError":
    """A pre-window Kiro helper refusal as the ephemeral policy error the API reports.

    Its rule is the refusal's own code (#1167 Phase 2); the detail carries no
    server path. Logged and counted in the name's archive like every refusal.
    """
    if isinstance(error, KiroLaunchRefusal):
        detail = error.detail
    else:
        text = str(error)
        detail = text.split(": ", 1)[1] if text.startswith(f"{error.code}: ") else text
    policy = ephemeral_service.EphemeralPolicyError(error.code, detail)
    ephemeral_service.report_launch_refusal(agent_profile, caller_id, policy)
    return policy


#: A helper runs only on v3 (``kiro_ephemeral_engine:v2``), so its version and
#: wrapper refusals name these in place of "retry with engine 'v2'" (#1167 Phase 2).
_HELPER_SUPPORTED_CLI = "Use a supported kiro-cli version: a Kiro helper runs only on engine 'v3'."
_HELPER_VERIFIED_CLI = (
    "Use a verified kiro-cli version, or have the operator opt in with "
    "kiro.v3_allow_unverified_versions: a Kiro helper runs only on engine 'v3'."
)


def _helper_v3_refusal(error: KiroV3Refusal) -> KiroV3Refusal:
    """A version refusal with the helper's remedy and the same code; any other as it is."""
    if isinstance(error, KiroV3UnverifiedVersionError):
        return KiroV3UnverifiedVersionError(error.version, remedy=_HELPER_VERIFIED_CLI)
    if isinstance(error, KiroV3UnsupportedVersionError):
        return KiroV3UnsupportedVersionError(error.version, remedy=_HELPER_SUPPORTED_CLI)
    return error


def _helper_capability_error(error: KiroCapabilityError) -> KiroCapabilityError:
    """The probe's version or missing-flag refusal with the helper's remedy, same kind.

    Other probe messages stay intact here. The launch path wraps only the final
    helper failure as a structured, archived policy refusal after model fallback.
    """
    if error.kind == KiroV3UnsupportedVersionError.code:
        message = str(KiroV3UnsupportedVersionError(error.version, remedy=_HELPER_SUPPORTED_CLI))
    elif (
        error.kind == "unsupported_capability"
        and error.capability
        and str(error)
        == missing_flag_message(error.engine, error.capability, error.version, MISSING_FLAG_REMEDY)
    ):
        message = missing_flag_message(
            error.engine, error.capability, error.version, _HELPER_SUPPORTED_CLI
        )
    else:
        return error
    return KiroCapabilityError(
        error.kind, error.engine, message, capability=error.capability, version=error.version
    )


def _helper_engine(
    agent_profile: str, caller_id: Optional[str], engine: Any, profile: Optional[AgentProfile]
) -> KiroEngine:
    """An ephemeral Kiro helper runs on v3 (#1167 Phase 2).

    No engine, ``v3`` and ``kas`` resolve to v3; ``v2`` refuses before bind with
    ``kiro_ephemeral_engine:v2``. An explicit engine and the profile's must
    still agree, as for every Kiro launch. Provisional (#1167).
    """
    profile_engine = getattr(profile, "engine", None)
    if engine is None and profile_engine is None:
        return KiroEngine.V3
    resolved = resolve_kiro_engine(explicit=engine, profile=profile_engine)
    if resolved != KiroEngine.V3:
        raise _ephemeral_kiro_refusal(
            agent_profile,
            caller_id,
            KiroLaunchRefusal(
                "kiro_ephemeral_engine:v2",
                "an ephemeral Kiro helper runs on the v3 engine only; omit the engine, or "
                "pass v3",
            ),
        )
    return resolved


def _helper_stage_a(
    agent_profile: str, caller_id: Optional[str], env_vars: Optional[dict[str, str]]
) -> Tuple[ResolvedKiroCli, Path, KiroGlobalHome]:
    """Stage A of a Kiro helper launch, before the probe and before bind (#1167 Phase 2).

    First the legacy-copy guard: the probe home and its placeholders, then
    what Kiro would copy from ``~/.kiro`` (stat only). Then the kiro-cli to run,
    and the forwarded-home and herdr-path refusals. A refusal returns the
    claim. Blocking I/O: callers to_thread it.
    """
    from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend, herdr_arg_is_safe

    try:
        probe_home = kiro_launch_home.ensure_probe_home()
        global_home = kiro_launch_home.check_kiro_global_home(probe_home)
        kiro_cli = kiro_launch_home.resolve_kiro_cli()
        if env_vars and kiro_launch_home.KIRO_HOME_ENV in env_vars:
            raise KiroLaunchRefusal(
                "kiro_home_invalid:forwarded",
                "an ephemeral Kiro helper runs from its own CAO-owned KIRO_HOME; "
                "do not forward one in env_vars",
            )
        sample = kiro_launch_home.kiro_home_path("0" * 8)
        if isinstance(get_backend(), HerdrBackend) and not herdr_arg_is_safe(
            f"{kiro_launch_home.KIRO_HOME_ENV}={sample}"
        ):
            raise KiroLaunchRefusal(
                "kiro_home_invalid:unsafe_path",
                "the CAO home path has characters herdr cannot pass to a pane",
            )
    except KiroLaunchRefusal as exc:
        raise _ephemeral_kiro_refusal(agent_profile, caller_id, exc) from None
    return kiro_cli, probe_home, global_home


def _check_helper_workspace(
    agent_profile: str, caller_id: Optional[str], cwd: str, user_home: str
) -> None:
    """Phase 1's workspace check for a helper, plus ``HOME``'s own rule; refuses before bind."""
    try:
        check_kiro_helper_workspace(cwd, user_home)
    except KiroV3Refusal as exc:
        raise _ephemeral_kiro_refusal(agent_profile, caller_id, exc) from None


def _remove_unowned_kiro_home(prepared: KiroLaunchHome) -> None:
    """Remove a prepared Kiro home no provider owns; the sweep retries a failure."""
    try:
        if not ephemeral_service.remove_kiro_home(prepared.terminal_id):
            logger.warning("Kiro home for terminal %s retained for a retry", prepared.terminal_id)
    except Exception:  # noqa: BLE001 - cleanup must not replace the launch's own error
        logger.exception("Removing the Kiro home for terminal %s failed", prepared.terminal_id)


def _prepare_kiro_launch(
    agent_profile: str,
    caller_id: Optional[str],
    profile: AgentProfile,
    allowed_tools: List[str],
    terminal_id: str,
    working_directory: str,
    kiro_cli: ResolvedKiroCli,
    global_home: KiroGlobalHome,
    model: Optional[str],
    effort: Optional[str],
    version: Optional[str],
    schema: KiroV3EngineSchema,
    borrowed_schema_version: Optional[str] = None,
) -> KiroLaunch:
    """Stage B of a Kiro helper launch, after bind and before the window (#1167 Phase 2).

    Renders the helper's universal agent file from the profile Step 0 verified,
    creates and seeds the home with its sentinel and placeholders, checks both
    agent files from disk with CAO's v3 validator for this grant and the
    probed schema, runs the workspace check again on the final cwd (a worktree
    included), and seals the home. Any refusal removes the home again.
    Blocking I/O: callers to_thread it.
    """
    prepared: Optional[KiroLaunchHome] = None
    try:
        grant = kiro_launch_home.kiro_helper_grant(allowed_tools)
        payload = kiro_launch_home.render_helper_agent(agent_profile, profile, grant, terminal_id)
        prepared = kiro_launch_home.create_launch_home(
            terminal_id, agent_profile, payload, global_home
        )
        kiro_launch_home.verify_launch_home(prepared, sealed=False)
        kiro_launch_home.check_helper_files(prepared, grant, schema)
        check_kiro_helper_workspace(working_directory, global_home.user_home)
        kiro_launch_home.seal_launch_home(prepared)
        ephemeral_service.record_kiro_event(
            terminal_id,
            "kiro_home_prepared",
            home=str(prepared.home),
            hashes=prepared.hashes(),
            placeholder=prepared.powers.record(),
            global_home=global_home.record(),
            kiro_cli=kiro_cli.path,
            kiro_cli_target=kiro_cli.target,
            kiro_version=version,
            schema=schema.engine,
            **(
                {"admission": "observed", "borrowed_from": borrowed_schema_version}
                if borrowed_schema_version is not None
                else {}
            ),
        )
    except KiroV3Refusal as exc:
        if prepared is not None:
            _remove_unowned_kiro_home(prepared)
        raise _ephemeral_kiro_refusal(agent_profile, caller_id, exc) from None
    except BaseException:
        if prepared is not None:
            _remove_unowned_kiro_home(prepared)
        raise
    return KiroLaunch(
        home=prepared,
        kiro_cli=kiro_cli,
        grant=tuple(grant),
        working_directory=working_directory,
        model=model,
        effort=effort,
        version=version,
        schema=schema.engine,
    )


def _add_kiro_home_to_window_env(env: Dict[str, str], kiro_launch: Optional[KiroLaunch]) -> None:
    """Put the per-launch home in the window's own env, never in ``env_vars``.

    Kiro's shell integration runs ``kiro-cli init`` and ``pre-cmd`` in the pane
    with the pane's ``KIRO_HOME``; ``env_vars`` would persist into the session
    and reach every later window in it. The command assigns it as well, so an
    rc file's export cannot change it. On a new session the window's env is
    also the backend's session env, so ``_keep_kiro_home_out_of_session``
    replaces it there once the session exists.
    """
    if kiro_launch is not None:
        env[kiro_launch_home.KIRO_HOME_ENV] = str(kiro_launch.home.home)


def _keep_kiro_home_out_of_session(session_name: str, kiro_launch: Optional[KiroLaunch]) -> None:
    """Give a session this launch just created back its own KIRO_HOME (#1167 Phase 2).

    tmux's ``new-session -e`` makes the first window's env the session's own, so
    every later window in the session would start with this helper's
    ``KIRO_HOME``, and the release would stop those windows' processes as owners
    of the home. The session gets back the ``KIRO_HOME`` it would have had
    without the launch (the server's own, if CAO forwards one), and the first
    pane keeps its value. Called inside the create's rollback guard: when the
    backend cannot put it back, the session is torn down and the launch fails.
    """
    if kiro_launch is not None:
        get_backend().restore_session_env(
            session_name, kiro_launch_home.KIRO_HOME_ENV, str(kiro_launch.home.home)
        )


def _keep_terminal_id_out_of_session(session_name: str, terminal_id: str) -> None:
    """Keep the first terminal's ``CAO_TERMINAL_ID`` out of the session it creates.

    tmux's ``new-session -e`` makes the first window's env the session's own, so
    every window a person later opens in the session would start with the first
    terminal's id. Every CLI that reads ``CAO_TERMINAL_ID`` would then act as
    that terminal there: ``cao launch`` would record it as the creator of what
    it launches and bound the launch by its ceiling. CAO's own windows set their
    id explicitly, so none relies on the inherited value. Called inside the
    create's rollback guard, like ``_keep_kiro_home_out_of_session``.
    """
    get_backend().restore_session_env(session_name, "CAO_TERMINAL_ID", terminal_id)


def _role_labels(agent_profile: str, caller_id: Optional[str]) -> dict[str, str]:
    """Labels written with a terminal: its profile and, for a worker, its caller.

    An empty profile or caller adds no key, so a label never carries an empty value.
    """
    labels: dict[str, str] = {}
    if agent_profile:
        labels["cao.profile"] = agent_profile
    if caller_id:
        labels["cao.caller"] = caller_id
    return labels


async def create_terminal(
    provider: str,
    agent_profile: str,
    session_name: Optional[str] = None,
    new_session: bool = False,
    working_directory: Optional[str] = None,
    allowed_tools: Optional[list[str]] = None,
    registry: PluginRegistry | None = None,
    env_vars: Optional[dict[str, str]] = None,
    caller_id: Optional[str] = None,
    defer_init: bool = False,
    initial_message: Optional[str] = None,
    initial_message_orchestration_type: Optional[OrchestrationType] = None,
    engine: Optional[KiroEngine | str] = None,
    kiro_capability_probe: Optional[Callable[[KiroEngine, set[str]], KiroCapabilities]] = None,
    model: Optional[str] = None,
    resume_session_id: Optional[str] = None,
    use_worktree: bool = False,
    group: Optional[List[str]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
    lookup_only: bool = False,
    claim_id: Optional[str] = None,
    description: Optional[str] = None,
    create_working_directory: bool = False,
    launch_plan: "LaunchPlan | None" = None,
    delegating_terminal_id: Optional[str] = None,
    caller_ceiling: Optional[list[str]] = None,
    *,
    inject_memory_at_start: bool = False,
    memory_pack: Optional[dict[str, Any]] = None,
    spawn_primitive: str = "unknown",
    launched_from_terminal_id: Optional[str] = None,
    lineage_run_id: Optional[str] = None,
    stop_hook_workplace: Optional[str] = None,
) -> Terminal:
    """Create a new terminal with an initialized CLI agent.

    This function orchestrates the complete terminal creation workflow:
    0. If ``idempotency_key`` maps to a terminal from a prior call, return
       IT instead -- no tmux window, no provider process, no new DB row
    1. Generate unique terminal ID and window name
    2. Create tmux session/window (new or existing)
    3. Save terminal metadata to database
    4. Initialize the CLI provider (starts the agent)
    5. Set up terminal logging via tmux pipe-pane

    Args:
        provider: Provider type string (e.g., "kiro_cli", "claude_code")
        agent_profile: Name of the agent profile to use
        session_name: Optional custom session name. If not provided, auto-generated.
        new_session: If True, creates a new tmux session. If False, adds to existing.
        working_directory: Optional working directory for the terminal shell
        env_vars: Operator-forwarded env vars (``cao launch --env``). On
            ``new_session=True``, these are stored on the session record and
            inherited by every worker spawned later in the same session. On
            ``new_session=False``, the persisted session vars are merged in
            automatically and the explicit ``env_vars`` argument is merged on
            top, winning on key conflict — per-step vars (e.g. workflow
            routing ids) must reach the window even inside an existing
            session. See issues #248 and #408.
        caller_id: Terminal ID of the supervisor that created this terminal
            via handoff/assign. Recorded so send_message can route callbacks
            structurally instead of parsing IDs out of message text (issue #284).
            None for operator-launched terminals. When set, the caller's STORED
            ROW also bounds this terminal: its resolved ``allowed_tools`` must
            fit inside the caller's recorded delegation ceiling and its own
            ceiling is capped by it (``utils/delegation.py``); a caller whose
            row cannot be read refuses the create (fail closed). A client
            ``allowed_tools`` list is therefore never trusted beyond what the
            caller may delegate.
        delegating_terminal_id: The terminal whose stored ceiling bounds this
            create when it is NOT recorded as ``caller_id``. Workflow steps use
            it: the agent that ran ``workflow_run`` is not the step's callback
            parent, but the step still inherits its ceiling. Ignored when
            ``caller_id`` is set (the caller row wins).
        caller_ceiling: A ceiling ASSERTED by the client, for a caller whose
            row lives on another node (``assign``/``handoff`` with
            ``target_host``). Accepted only when neither ``caller_id`` nor
            ``delegating_terminal_id`` names a local row; the created
            terminal is bounded by it exactly as by a stored ceiling. The
            client sends its own stored ceiling and refuses to place on a node
            that does not advertise ``delegation_ceiling`` in ``/health``.
        spawn_primitive: Data Foundation P0. Which ``SPAWN_PRIMITIVES`` member
            this launch is; recorded on its ``spawn_edges`` row only. Every
            in-process caller passes it (``test_spawn_edges_paths.py``).
        launched_from_terminal_id: Data Foundation P0, lineage only. The
            ``CAO_TERMINAL_ID`` of the shell that asked for this launch. It is
            the parent only when no stronger key resolves one and it names a
            local terminal row; it never reaches ``caller_id``, never bounds a
            ceiling and never routes a callback.
        lineage_run_id: Data Foundation P0, lineage only. The workflow run this
            launch belongs to when ``CAO_WORKFLOW_RUN_ID`` in ``env_vars`` is a
            private execution key instead (single-step replay).
        engine: Explicit Kiro engine. For Kiro, it must agree with the selected
            profile's engine when both are present; omitted resolves to v2.
        kiro_capability_probe: Optional test seam for the bounded wrapper probe.
        model: Explicit per-call model override, forwarded to the provider
            (where supported -- see each provider's own __init__) ahead of
            the agent profile's own static `model` field. Lets a caller
            (e.g. MCP handoff/assign's own `model` parameter) pin a specific
            model for one worker without needing a dedicated agent profile.
            None = behavior unchanged (profile.model, if any, still applies).
        use_worktree: If True, provision an isolated ``git worktree`` (issue
            #100) for this terminal instead of using ``working_directory`` as
            given -- resolves the repo root from ``working_directory`` (or the
            server's own cwd when unset), creates a fresh worktree on its own
            branch there, and overrides ``working_directory`` to the new
            worktree path before the tmux session/window is created. Requires
            the resolved directory to actually be inside a git repository.
        group: Ordered, general-to-specific grouping array for list_siblings
            discovery (#432). None = this terminal opts out of discovery.
        metadata: Free-form JSON describing what this terminal is doing.
            Also updatable later by the running agent via the
            ``update_metadata`` MCP tool.
        lookup_only: Review on PR #773. Resolve ``idempotency_key`` to the
            terminal a prior call committed and return it at once -- without
            waiting for that call's provider initialization and without ever
            allocating. Raises ``IdempotencyKeyNotFound`` when the key maps to
            no live terminal. The same fingerprint check as any other replay
            applies, so this is not a fingerprint-blind lookup. The returned
            terminal may still be initializing: it is an identity for
            inspection and cleanup, not permission to send input. A key that
            is unused and a key claimed by a DIFFERENT request both raise
            ``IdempotencyKeyNotFound`` (issue #944), so a lookup cannot tell
            whether someone else is using a key.
        idempotency_key: Review on PR #634, issue #616. When given and a PRIOR
            call already created a terminal for the SAME KEY **and the same
            request**, that terminal is returned as-is and nothing else in
            this function runs -- no tmux window, no provider process, no new
            DB row. This is what makes a retry after a lost response safe:
            the caller that never saw the first response (e.g. a killed CLI
            process) can call again with the SAME key and land on the terminal
            the first, already-committed attempt produced, instead of creating
            a second worker. Persisted atomically with the terminal row (see
            ``database.create_terminal``); ``None`` (default) is the existing,
            unprotected behavior every current caller keeps.

            The key does NOT identify the request on its own -- it is matched
            together with a fingerprint of ELEVEN fields (see
            ``_request_fingerprint``), and the pair is the stored key (see
            ``_scoped_idempotency_key``, issue #944). Presenting a key that a
            DIFFERENT request already claimed therefore creates a fresh
            terminal for THIS request, idempotent for its own retries, rather
            than handing back a terminal that answers someone else's question.
            It is deliberately not refused: a 409 there, against a 201 or 404
            for an unused key, told a caller whether the key was in use. A key
            whose terminal no longer exists is treated as stale and simply
            creates fresh.

            THE FIELD SET IS CLOSED BY ENUMERATION, not by however many review
            rounds happened to run. Every caller-reachable parameter of BOTH
            create endpoints -- ``POST /sessions`` (including everything
            ``CreateSessionBody`` and the shared ``_CreateMessageBody`` carry)
            and ``POST /sessions/{name}/terminals`` -- is classified below,
            hashed or excluded-with-a-reason. Adding a parameter to either
            endpoint means classifying it here.

            HASHED (14) -- these determine what the terminal IS, or what
            privileges and context it launches with:
            ``provider``, ``agent_profile``, ``session_name``,
            ``working_directory``, ``caller_id``, ``model``, ``use_worktree``,
            ``engine``, ``allowed_tools``, ``env_vars``,
            ``resume_session_id``, ``initial_message``,
            ``initial_message_orchestration_type``,
            ``inject_memory_at_start``.

            EXCLUDED, each for a checked reason:

            - ``idempotency_key`` itself. It is the lookup key; hashing it
              would make every key match only itself.
            - ``group`` and ``metadata``. Discovery labels that are separately
              mutable AFTER creation via ``PATCH /terminals/{id}/group`` and
              the ``update_metadata`` MCP tool, so a create-time key is not
              their integrity boundary -- a caller who cares about their value
              cannot rely on creation to fix it anyway.
            - ``delegation_message`` and ``delegation_kind``. These never reach
              this function: the handler converts them into a launch plan that
              selects a decision, not the terminal's identity. A genuine retry
              re-sends them. The plan stays outside the fingerprint; a key hit
              binds its decision rows ``not_launched``, as documented for replay.
            - ``defer_init``. Excluded, and this one was decided against the
              instinct that it looks like identity, because three things check
              out against the code:
              (a) On ``POST /sessions`` it is not caller-settable at all --
              ``session_service.create_session`` derives it as
              ``defer_init=initial_message is not None``. Hashing it would
              therefore make two otherwise-identical requests conflict purely
              because one supplied a message and the other did not, i.e. it
              would partially hash ``initial_message`` through the back door,
              contradicting the deliberate decision above not to hash the
              prompt.
              (b) It leaves NO permanent difference in the created terminal.
              The only row column it touches is ``shell_command``, which the
              deferred path sets to ``None`` up front and then writes after
              ``provider.initialize()`` returns, converging on the same value
              the synchronous path records immediately.
              (c) On a key HIT the returned status is read live by
              ``get_terminal``, not taken from this request, so ``defer_init``
              cannot change what a hit returns. And the short-circuit never
              waits for initialisation for ANY caller -- that is its purpose --
              so there is no wait guarantee here for a differing
              ``defer_init`` to violate. Hashing it would manufacture
              conflicts while buying no guarantee.
            - ``memory_manager``. Never reaches this function: the endpoint
              uses it to spawn a SEPARATE sidecar terminal with
              ``agent_profile="memory_manager"`` in a background task, so it
              cannot alter the identity of the terminal this key maps to.
              Excluded from the fingerprint, and no longer a duplication hole:
              the spawn is gated only on the flag's truthiness and this
              function still returns the same ``Terminal`` shape whether it
              created one or matched a key, so the endpoint cannot tell a reuse
              from a fresh create -- it therefore hands the sidecar its OWN key
              derived from the caller's (``<key>:memory-manager-sidecar``),
              making that create idempotent in its own right instead of relying
              on a signal it cannot get. A keyed retry now resolves to the
              first call's sidecar rather than spawning a second one.
            - ``new_session``. Not a caller parameter on either endpoint --
              each route passes its own fixed value -- so no caller can vary
              it under a shared key.
            - Framework and auth parameters (``request``,
              ``background_tasks``, ``_scopes``) and the ``body`` wrapper
              itself, which is expanded into its fields above.

            ``engine`` being in that set also closes a validation BYPASS
            (review on PR #634). The Kiro engine checks below run AFTER this
            short-circuit, so a key hit used to return 200 for an ``engine``
            the very same request would otherwise have been rejected with 400.
            A first call carrying an invalid engine raises before any terminal
            or key row is written, so a key hit implies the STORED engine was
            valid -- and any later differing engine now mismatches the
            fingerprint, misses the replay, and reaches the validator itself.

            A USED key + invalid engine is therefore rejected exactly as a
            FRESH key + invalid engine is: 404 on
            ``POST /sessions/{name}/terminals`` (400 on ``POST /sessions``),
            because the validator raises a BARE ``ValueError`` -- not a
            ``KiroCapabilityError`` -- so it falls past that route's 400 arm to
            its generic "not found" arm. That mapping is PRE-EXISTING and
            deliberately not fixed here.

            This resolves an apparent tension with the commit directly beneath
            this one, which stopped ``engine`` being forwarded to a non-Kiro
            provider on the handoff reuse path. That change treats ``engine``
            as provider-SPECIFIC; this one treats it as part of request
            IDENTITY. Both hold: precisely because ``engine`` only means
            something for one provider, two requests differing in it are
            different requests, and the pair must not be conflated by a key.

            Two accepted residuals, recorded so they are not mistaken for
            bugs. Note neither is an exclusion from the field set above --
            those are enumerated there with their reasons; these are limits of
            what a fingerprint over those fields can distinguish:

            1. Two callers that BOTH have ``caller_id=None`` and are otherwise
               identical in all eleven fields are indistinguishable by
               fingerprint, so the second reuses the first's terminal. At that
               point the two requests are the same request by every property
               the server can observe, and reuse is the defensible answer.
               This is a REAL case rather than a hypothetical one, and
               specifically on the fresh-session path: ``POST /sessions``
               takes an optional ``caller_id`` only from ``cao launch`` run
               inside a CAO terminal, so every keyed operator launch arrives
               with ``caller_id=None`` and this residual is the norm there,
               not the exception.
            2. The DELIVERED PROMPT is not hashed, so two same-shape requests
               carrying different messages reuse one terminal. This is
               deliberate and must not be "fixed" by adding the prompt -- a
               genuine retry re-sends the same prompt, and these create
               endpoints are not the prompt's owner.

            KNOWN DIVERGENCE, stated so the next reader need not rediscover
            it: even with eleven fields this remains a WEAKER contract than
            the other reuse path in this repo.
            ``agent_step._validate_reused_terminal`` RAISES on a provider or
            engine mismatch against the PERSISTED row, and ``RunStepRequest``
            rejects ``env_vars`` combined with ``reuse_terminal_id`` outright.
            Here a mismatch is refused only insofar as it changes one of the
            eleven hashed fields, and the comparison is
            request-against-request rather than
            request-against-persisted-metadata. The practical gap: a field
            that is excluded above, or a difference between the request and
            what the mapped terminal actually persisted, is not caught here.

    Returns:
        Terminal object with all metadata populated

    Raises:
        ValueError: If session already exists (new_session=True) or not found (new_session=False)
        WorkingDirectoryError: If the ``working_directory`` the caller supplied
            is refused: it does not exist and ``create_working_directory`` is
            not set, the path policy blocks it, or it cannot be created. A 400
            on all three create routes.
        IdempotencyKeyNotFound: If ``lookup_only`` and no terminal is
            recorded for this key AND this request (HTTP 404)
        TerminalRecordCorruptError: If the terminal a key maps to has a stored
            row that does not satisfy the ``Terminal`` model (HTTP 500)
        TerminalLimitError: If the node's tracked-terminal cap (CAO_MAX_TERMINALS /
            server.max_terminals; unset = unlimited) is already reached
        TimeoutError: If provider initialization times out
    """
    if memory_pack is not None:
        from cli_agent_orchestrator.services.memory_briefing import check_memory_pack

        memory_pack = check_memory_pack(memory_pack)
    state = _EphemeralLaunchState()
    try:
        return await _create_terminal_unguarded(
            provider=provider,
            agent_profile=agent_profile,
            session_name=session_name,
            new_session=new_session,
            working_directory=working_directory,
            allowed_tools=allowed_tools,
            registry=registry,
            env_vars=env_vars,
            caller_id=caller_id,
            defer_init=defer_init,
            initial_message=initial_message,
            initial_message_orchestration_type=initial_message_orchestration_type,
            engine=engine,
            kiro_capability_probe=kiro_capability_probe,
            model=model,
            resume_session_id=resume_session_id,
            use_worktree=use_worktree,
            group=group,
            metadata=metadata,
            description=description,
            idempotency_key=idempotency_key,
            lookup_only=lookup_only,
            claim_id=claim_id,
            create_working_directory=create_working_directory,
            launch_plan=launch_plan,
            delegating_terminal_id=delegating_terminal_id,
            caller_ceiling=caller_ceiling,
            inject_memory_at_start=inject_memory_at_start,
            memory_pack=memory_pack,
            spawn_primitive=spawn_primitive,
            launched_from_terminal_id=launched_from_terminal_id,
            lineage_run_id=lineage_run_id,
            stop_hook_workplace=stop_hook_workplace,
            ephemeral_state=state,
        )
    except BaseException as exc:
        if state.bound_terminal_id is None:
            if claim_id is not None:
                ephemeral_service.end_claim(agent_profile, claim_id)
        elif isinstance(exc, asyncio.CancelledError):
            ephemeral_service.release(state.bound_terminal_id, "launch_failed")
            if state.kiro_home is not None:
                # Prepared after bind, before any provider took it over (#1167
                # Phase 2); the sweep retries if this cannot finish.
                _remove_unowned_kiro_home(state.kiro_home)
        raise


async def _create_terminal_unguarded(
    provider: str,
    agent_profile: str,
    session_name: Optional[str] = None,
    new_session: bool = False,
    working_directory: Optional[str] = None,
    allowed_tools: Optional[list[str]] = None,
    registry: PluginRegistry | None = None,
    env_vars: Optional[dict[str, str]] = None,
    caller_id: Optional[str] = None,
    defer_init: bool = False,
    initial_message: Optional[str] = None,
    initial_message_orchestration_type: Optional[OrchestrationType] = None,
    engine: Optional[KiroEngine | str] = None,
    kiro_capability_probe: Optional[Callable[[KiroEngine, set[str]], KiroCapabilities]] = None,
    model: Optional[str] = None,
    resume_session_id: Optional[str] = None,
    use_worktree: bool = False,
    group: Optional[List[str]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
    lookup_only: bool = False,
    claim_id: Optional[str] = None,
    description: Optional[str] = None,
    create_working_directory: bool = False,
    launch_plan: "LaunchPlan | None" = None,
    delegating_terminal_id: Optional[str] = None,
    caller_ceiling: Optional[list[str]] = None,
    *,
    inject_memory_at_start: bool = False,
    memory_pack: Optional[dict[str, Any]] = None,
    spawn_primitive: str = "unknown",
    launched_from_terminal_id: Optional[str] = None,
    lineage_run_id: Optional[str] = None,
    stop_hook_workplace: Optional[str] = None,
    ephemeral_state: _EphemeralLaunchState,
) -> Terminal:
    """Create body; the caller compensates an unbound claim or a cancelled bind."""
    # Idempotency resolution runs BEFORE the terminal cap check below, and the
    # order is deliberate: a key HIT returns an already-existing terminal and
    # allocates nothing, so charging it against the cap would 429 a legitimate
    # retry on a full node -- the one case this feature exists to make safe.
    # The cap still precedes every actual allocation (worktree, tmux window, DB
    # row, provider process), which is all its own placement-guard needs.
    _last_create_was_replay.set(False)
    if lookup_only and not idempotency_key:
        raise ValueError("lookup_only requires an idempotency_key")
    from cli_agent_orchestrator.utils.description import normalize_description

    description = normalize_description(description, truncate=True)
    request_fingerprint: Optional[str] = None
    storage_key: Optional[str] = None
    if idempotency_key:
        request_fingerprint = _request_fingerprint(
            provider,
            agent_profile,
            session_name,
            working_directory,
            caller_id,
            model,
            use_worktree,
            engine,
            allowed_tools,
            env_vars,
            resume_session_id,
            initial_message,
            initial_message_orchestration_type,
            claim_id,
            description,
            caller_ceiling=caller_ceiling,
            delegating_terminal_id=delegating_terminal_id,
            inject_memory_at_start=inject_memory_at_start,
            memory_pack=memory_pack,
            stop_hook_workplace=stop_hook_workplace,
        )
        # Issue #944: look up, store and delete under the fingerprint-scoped
        # key, never the bare one. A different request under the same key
        # finds nothing here, the same as a key nobody has used.
        storage_key = _scoped_idempotency_key(idempotency_key, request_fingerprint)
        existing_record = get_idempotency_record(storage_key)
        existing_terminal_id = existing_record.terminal_id if existing_record else None
        if existing_terminal_id is not None:
            # Only the LOOKUP is guarded. `Terminal(**row)` is deliberately
            # OUTSIDE this try (review on PR #634): pydantic's ValidationError
            # subclasses ValueError, so a single try around both would catch a
            # row that EXISTS but does not validate and treat it as an absent
            # one -- deleting a LIVE terminal's mapping below and creating a
            # second worker for the same key, which is the exact duplication
            # this feature exists to prevent, reported as "no longer exists".
            # The `terminals` row and the `Terminal` model genuinely differ
            # (no `working_directory` on the model, `metadata` vs
            # `metadata_json`), so a future column rename reaches this arm; it
            # must fail loudly rather than silently duplicate the job.
            #
            # A damaged first-task record would fail that model, or the read of
            # the row itself, and the caller would never hear about that task
            # (#882). So it is repaired before the row is read.
            _repair_damaged_initial_delivery(existing_terminal_id)
            try:
                row = get_terminal(existing_terminal_id)
            except (ValueError, TerminalRecordCorruptError) as exc:
                # A row that is there but cannot be read raises
                # TerminalRecordCorruptError. Only a missing row is absent: for
                # the other one the worker may be live, and a second one would
                # run the same task.
                if existing_terminal_id in list_terminal_ids():
                    raise TerminalRecordCorruptError(
                        f"terminal {existing_terminal_id!r} is mapped by "
                        f"idempotency_key {idempotency_key!r} but its stored row "
                        f"cannot be read: {exc}. Check the worker's terminal, and use a "
                        "new idempotency key if the worker is gone."
                    ) from exc
                # A failed original deletes its row during rollback before it
                # removes its waiter (review on PR #773). A replay that lands in
                # that window must report the original's failure, keeping the
                # mapping, rather than read the missing row as stale and start a
                # second worker for the key.
                waiter = _pending_sync_inits.get(existing_terminal_id)
                if waiter is not None and not lookup_only:
                    await waiter.settled.wait()
                    if waiter.error is not None:
                        raise _failed_replay_error(
                            existing_terminal_id, idempotency_key, waiter.error
                        ) from waiter.error
                # The key's mapping outlived the terminal it pointed to (e.g.
                # a completed-and-torn-down handoff, retried long after the
                # fact) -- there is nothing left to recover, so fall through
                # and create fresh rather than raising on an operator who
                # simply reused a key from a job that already finished.
                #
                # The stale row must be deleted FIRST (review on PR #634):
                # deleting a terminal does not cascade to idempotency_keys, so
                # leaving this row in place would make the replacement
                # terminal's own idempotency insert below collide on the same
                # primary key and raise IntegrityError -- turning a graceful
                # fallthrough into a guaranteed 500 on every such retry. The
                # expected_terminal_id guard makes this a compare-and-delete:
                # if a concurrent caller already replaced the mapping, this
                # deletes nothing and this attempt's own insert below is the
                # one that raises IntegrityError instead.
                delete_idempotency_key(storage_key, existing_terminal_id)
                logger.info(
                    "idempotency_key %r maps to terminal %r, which no longer exists; "
                    "creating a new terminal",
                    idempotency_key,
                    existing_terminal_id,
                )
            else:
                # The mapped terminal still exists. No fingerprint comparison is
                # needed: the storage key already includes the fingerprint, so
                # only this same request can have produced this mapping.
                # A genuine retry: same key, same request. Return the terminal
                # the first call produced without doing any real work -- the
                # property haofeif signed off on.
                #
                # If that first call is a synchronous create still inside
                # provider.initialize(), wait for it first: the replay must
                # give back what the original would, a READY terminal, not one
                # whose provider is still starting (review on PR #773). The
                # replay's own defer_init does not matter here: it is not part
                # of the request fingerprint, and only a synchronous original
                # registers a waiter, so a waiter means the original promised
                # a ready terminal. lookup_only is the one explicit way to get
                # the identity without waiting.
                waiter = _pending_sync_inits.get(existing_terminal_id)
                if waiter is not None and not lookup_only:
                    await waiter.settled.wait()
                    if waiter.error is not None:
                        raise _failed_replay_error(
                            existing_terminal_id, idempotency_key, waiter.error
                        ) from waiter.error
                    row = get_terminal(existing_terminal_id)
                try:
                    _bind_decision_launch(launch_plan, launch_status="not_launched")
                    terminal = Terminal(**row)
                except ValidationError as exc:
                    # Re-raised as a non-ValueError so a corrupt STORED row is
                    # reported as a 500 rather than being blamed on the caller
                    # as a 400/404. See TerminalRecordCorruptError.
                    raise TerminalRecordCorruptError(
                        f"terminal {existing_terminal_id!r} is mapped by "
                        f"idempotency_key {idempotency_key!r} but its stored row does "
                        f"not satisfy the Terminal model: {exc}"
                    ) from exc
                _last_create_was_replay.set(True)
                return terminal

    if lookup_only:
        # The key maps to no live terminal. A lookup never allocates: it exists
        # so a caller whose bounded wait expired can recover the identity of
        # work that IS committed, not start new work (review on PR #773).
        raise IdempotencyKeyNotFound(
            f"no terminal is recorded for idempotency_key {idempotency_key!r}"
        )

    # Per-node terminal cap (one-agent-per-pod k8s topology; worker pods set
    # CAO_MAX_TERMINALS=1). Checked FIRST, before any resource (worktree, tmux
    # window, DB row, provider process) is allocated, so a full node rejects
    # cleanly with nothing to roll back. Best-effort under concurrency: two
    # simultaneous creates can both pass the check (no cross-request lock),
    # which is acceptable for the cap's placement-guard purpose.
    max_terminals = get_max_terminals()
    if max_terminals is not None:
        tracked_count = count_runtime_allocated_terminals()
        if tracked_count >= max_terminals:
            raise TerminalLimitError(
                f"Terminal limit reached: this node already has {tracked_count} tracked "
                f"terminal(s) and CAO_MAX_TERMINALS/server.max_terminals is "
                f"{max_terminals}. Delete a terminal or target a different node."
            )

    terminal_id: Optional[str] = None
    # This launch's own id. Unlike the terminal id it never repeats.
    launch_uid = str(uuid.uuid4())
    sync_init_waiter: Optional[_SyncInitWaiter] = None
    created_terminal_facts: Optional[Dict[str, Any]] = None
    # The window name the failure handler rolls back. ``window_name`` itself is
    # first bound inside the try, so a failure before that point (capability
    # probe, worktree) would leave it unassigned; this mirror is set from the
    # create worker's result, the only point after which there is a window to
    # roll back, and is None before it.
    rollback_window_name: Optional[str] = None
    session_created = False  # tracks whether THIS call created the tmux session
    # harness-control#186: tracks whether THIS call created a new WINDOW in an
    # already-existing session (the `new_session=False` branch below — what
    # every MCP spawn/assign-into-existing-session call does). Independent of
    # `session_created` above: on failure, the cleanup path already tears
    # down the whole session (window included) when THIS call created a brand
    # new one, but had no equivalent for a window added to a session that
    # already existed — see the `except` block.
    window_created = False
    # Reassigned to the resolved repo root once a worktree is actually created
    # below (Step 1b), so the failure-cleanup path (the `except` block) knows
    # whether there is a worktree to roll back too. Still None if Step 1b never
    # ran (use_worktree=False) or itself failed before create_worktree returned.
    worktree_repo_root: Optional[str] = None
    try:
        # Resolve profile policy and Kiro engine BEFORE allocating any backend
        # resource. A v3 request must probe then fail closed with no window,
        # database row, FIFO, Herdr registration, or provider process.
        source = agent_profiles.ProfileSource.INSTALLED
        try:
            profile, source = agent_profiles.load_launch_profile(agent_profile)
            if source is agent_profiles.ProfileSource.EPHEMERAL:
                allowed_tools = ephemeral_service.prepare_ephemeral_launch(
                    agent_profile, model, allowed_tools, caller_id, provider
                )
        except agent_profiles.EphemeralProfileUnavailable:
            ephemeral_service.refuse_unavailable(agent_profile, caller_id)
        except FileNotFoundError:
            profile = None
        # Production loaders return AgentProfile. Treat a test double or an
        # otherwise malformed object as no selected profile rather than
        # accepting arbitrary attributes as configuration.
        if profile is not None and not isinstance(profile, AgentProfile):
            profile = None
        if (
            launch_plan is not None
            and launch_plan.provider is not None
            and (source is not agent_profiles.ProfileSource.EPHEMERAL or claim_id is None)
        ):
            # #1099: only the engine routes, and only a claimed ephemeral launch. Anything
            # else is a bug, refused here before any resource is allocated.
            raise RuntimeError("a launch plan routed a launch that is not a claimed ephemeral")
        if (
            launch_plan is not None
            and launch_plan.provider is not None
            and not capability_for(launch_plan.provider).routable
        ):
            # A routed Kiro helper would drop its planned effort and escape the sweep's
            # home retry, so it is refused before any resource or Kiro step (#1167).
            raise RuntimeError(
                f"a launch plan routed a launch to {launch_plan.provider}, "
                "which provider.route cannot route to yet"
            )
        # The request's provider stays the claim's identity: the fingerprint and the ephemeral
        # launch checks above used it, and the bind below compares it. Everything else that
        # depends on which CLI runs uses the launch provider (#1099).
        requested_provider = provider
        provider = resolve_launch_provider(launch_plan, provider)
        validate_profile_context(provider, profile, warn_ignored=True)
        decision_not_honored = False
        launch_model = resolve_launch_model(model, profile, launch_plan)
        launch_effort = resolve_launch_effort(launch_plan)
        model_honored = ProviderManager.provider_class(provider).honors_model(
            agent_profile=agent_profile,
            profile=profile,
            requested_model=launch_model,
        )

        kiro_v3_admission = None
        # An ephemeral Kiro helper (#1167 Phase 2): stage A's kiro-cli and the
        # ~/.kiro snapshot, then the launch stage B prepares after bind.
        kiro_helper: Optional[Tuple[ResolvedKiroCli, KiroGlobalHome]] = None
        kiro_launch: Optional[KiroLaunch] = None
        helper = source is agent_profiles.ProfileSource.EPHEMERAL
        if provider == ProviderType.KIRO_CLI.value:
            if helper:
                resolved_engine = _helper_engine(agent_profile, caller_id, engine, profile)
            else:
                resolved_engine = resolve_kiro_engine(
                    explicit=engine,
                    profile=getattr(profile, "engine", None),
                )
            if allowed_tools is None and profile is not None:
                from cli_agent_orchestrator.agent_plugins.mcp_delivery import grantable_server_names
                from cli_agent_orchestrator.utils.tool_mapping import resolve_allowed_tools

                mcp_server_names = grantable_server_names(profile)
                allowed_tools = resolve_allowed_tools(
                    profile.allowedTools, profile.role, mcp_server_names
                )
            # Kiro runs headlessly, so current CAO behavior always bypasses its
            # interactive approval prompt. Profile/MCP policy remains enforced
            # by CAO, while unrestricted profiles additionally force legacy UI.
            # Mirror the launch-time precedence (`model or profile.model`, see
            # _get_profile_model): probing the profile snapshot alone would let an
            # explicit override launch --model on a wrapper never probed for it.
            # A v3 launch also passes an effort as --effort (#1167), so the probe
            # asks for that flag too; v2's request is unchanged.
            # #1083: the plan's effort first, as for every provider (resolve_launch_effort),
            # then the profile's kiroConfig.effort; v2 takes no effort.
            planned_effort = launch_effort
            launch_effort = None
            if resolved_engine == KiroEngine.V3:
                try:
                    launch_effort = (
                        kiro_effort_value(planned_effort)
                        if planned_effort is not None
                        else kiro_effort(profile)
                    )
                except ValueError as exc:
                    # A coded refusal, so every create route answers 400 (the
                    # in-session and run-step routes map a bare ValueError to 404).
                    raise KiroV3LaunchError(
                        "kiro_v3_bad_effort",
                        f"{exc}. Fix the profile's kiroConfig.effort, or retry with engine 'v2'.",
                    ) from None
            requested = requested_kiro_capabilities(
                resolved_engine,
                model=launch_model,
                yolo=True,
                effort=launch_effort,
            )
            probe: Callable[..., KiroCapabilities] = (
                kiro_capability_probe or probe_kiro_capabilities
            )
            if helper:
                # Stage A (#1167 Phase 2), before the probe: nothing Kiro would
                # copy from ~/.kiro, an absolute kiro-cli, no forwarded KIRO_HOME;
                # then the probe runs that same binary under the probe home.
                resolved_cli, kiro_probe_home, global_home = await asyncio.to_thread(
                    _helper_stage_a, agent_profile, caller_id, env_vars
                )
                kiro_helper = (resolved_cli, global_home)
                probe = functools.partial(
                    probe,
                    executable=resolved_cli.path,
                    env=kiro_launch_home.kiro_env(kiro_probe_home),
                    allow_observed=True,
                )
            try:
                try:
                    capabilities = await asyncio.to_thread(probe, resolved_engine, requested)
                except KiroCapabilityError:
                    # A routed launch is refused, never relaunched on the profile's model, which
                    # is the fallback provider's (#1099).
                    if (
                        model
                        or launch_plan is None
                        or launch_plan.model is None
                        or launch_plan.provider is not None
                    ):
                        raise
                    launch_model = resolve_launch_model(model, profile)
                    requested = requested_kiro_capabilities(
                        resolved_engine, model=launch_model, yolo=True, effort=launch_effort
                    )
                    capabilities = await asyncio.to_thread(probe, resolved_engine, requested)
                    decision_not_honored = True
                    model_honored = ProviderManager.provider_class(provider).honors_model(
                        agent_profile=agent_profile, profile=profile, requested_model=launch_model
                    )
            except KiroCapabilityError as exc:
                if not helper:
                    raise
                error = _helper_capability_error(exc)
                # Convert once, after #1099's decided-model fallback. Keep the
                # rule in its field and remove its duplicate from the detail.
                detail = str(error).removeprefix(f"{error.kind}: ")
                raise _ephemeral_kiro_refusal(
                    agent_profile, caller_id, KiroLaunchRefusal(error.kind, detail)
                ) from None
            if resolved_engine == KiroEngine.V3:
                # #1167: the probed version must be allow-listed and verified
                # (or pending, with the operator's opt-in), and the policy
                # restricted.
                try:
                    kiro_v3_admission = require_kiro_v3_admissible(
                        capabilities, allowed_tools, allow_observed=helper
                    )
                except KiroV3Refusal as exc:
                    if not helper:
                        raise
                    raise _ephemeral_kiro_refusal(
                        agent_profile, caller_id, _helper_v3_refusal(exc)
                    ) from None
            if kiro_helper is not None and not use_worktree:
                # A5: the request's cwd, before bind. With a worktree the cwd does
                # not exist yet; stage B checks the final cwd either way.
                await asyncio.to_thread(
                    _check_helper_workspace,
                    agent_profile,
                    caller_id,
                    _resolve_working_directory(working_directory),
                    kiro_helper[1].user_home,
                )
        else:
            if engine is not None:
                raise ValueError("Kiro engine selection is only valid for provider 'kiro_cli'")
            resolved_engine = None

        # Resolve tool policy before persistence for non-Kiro providers too.
        if allowed_tools is None and profile is not None:
            from cli_agent_orchestrator.agent_plugins.mcp_delivery import grantable_server_names
            from cli_agent_orchestrator.utils.tool_mapping import resolve_allowed_tools

            mcp_server_names = grantable_server_names(profile)
            allowed_tools = resolve_allowed_tools(
                profile.allowedTools, profile.role, mcp_server_names
            )

        # Step 0c: Delegation ceiling (utils/delegation.py). Runs on EVERY
        # creation path -- in-session create, assign/handoff, run-step and
        # workflow steps, remote placement -- because this is the one function
        # they all reach, and before any backend resource is allocated. The
        # bounding ceiling comes from the CALLER'S STORED ROW (never from a
        # profile, which is how an intermediate ``role: supervisor`` profile
        # would otherwise launder privilege), or, for a caller on another node,
        # from the ceiling that caller asserted in the request. Whatever
        # ``allowed_tools`` the client sent is checked against it here, so the
        # server never trusts a client list beyond what the caller may delegate.
        bounding_id = caller_id if caller_id is not None else delegating_terminal_id
        if caller_ceiling is not None and bounding_id is not None:
            raise ValueError(
                "caller_ceiling is only accepted without caller_id/delegating_terminal_id: "
                "a caller with a row on this node is bounded by that row"
            )
        declared_ceiling = delegation.resolve_delegate_tools(
            getattr(profile, "delegateTools", None),
            getattr(profile, "role", None),
            allowed_tools,
        )
        parent_ceiling: Optional[List[str]] = None
        parent_profile_name: Optional[str] = None
        if bounding_id is not None:
            parent_row = get_terminal_metadata(bounding_id)
            if parent_row is None:
                raise DelegationCeilingError(
                    f"Delegation refused: caller terminal {bounding_id} has no registered "
                    f"row on this node, so its delegation ceiling cannot be evaluated and "
                    f"'{agent_profile}' is not launched. A remote caller must place through "
                    f"assign/handoff with target_host, which carries its ceiling.",
                    parent_id=bounding_id,
                    child_profile=agent_profile,
                )
            parent_profile_name = parent_row.get("agent_profile")
            try:
                parent_ceiling = delegation.ceiling_from_row(parent_row)
            except Exception as exc:  # noqa: BLE001  (an unresolvable ceiling must refuse)
                parent_ceiling = None
                logger.warning(
                    "delegation ceiling of caller %s could not be resolved: %s", bounding_id, exc
                )
            if parent_ceiling is None:
                raise DelegationCeilingError(
                    f"Delegation refused: the delegation ceiling of caller terminal "
                    f"{bounding_id} (profile '{parent_profile_name}') could not be resolved, "
                    f"so '{agent_profile}' is not launched. Relaunch the caller so its "
                    f"ceiling is recorded.",
                    parent_id=bounding_id,
                    child_profile=agent_profile,
                )
        else:
            # Remote placement (assign/handoff with target_host) is recognised by
            # the callback terminal the supervisor injects into the worker's env.
            # Such a create MUST carry the supervisor's ceiling: without it the
            # request would take the operator branch below and launch unbounded,
            # which is exactly what an older or edited client would produce. When
            # the callback terminal happens to have a row on THIS node (loopback,
            # single-node fleets), the asserted ceiling must fit inside what that
            # row records, and the ASSERTION then bounds the child: it is equal to
            # or narrower than the row, so using it never widens, and a client
            # that narrowed its own ceiling gets the narrower bound it asked for.
            remote_marker = (env_vars or {}).get(CALLBACK_TERMINAL_ID_ENV)
            if remote_marker and caller_ceiling is None:
                raise DelegationCeilingError(
                    f"Delegation refused: a remote placement for terminal {remote_marker} "
                    f"must carry caller_ceiling (the supervisor's recorded delegation "
                    f"ceiling); without it '{agent_profile}' would launch unbounded. "
                    f"Upgrade the placing node's cao so assign/handoff send it.",
                    parent_id=remote_marker,
                    child_profile=agent_profile,
                )
            if remote_marker and caller_ceiling is not None:
                local_row = get_terminal_metadata(remote_marker)
                if local_row is not None:
                    local_ceiling = delegation.ceiling_from_row(local_row)
                    if local_ceiling is None:
                        raise DelegationCeilingError(
                            f"Delegation refused: the delegation ceiling of terminal "
                            f"{remote_marker} (profile '{local_row.get('agent_profile')}') "
                            f"could not be resolved, so '{agent_profile}' is not launched. "
                            f"Relaunch it so its ceiling is recorded.",
                            parent_id=remote_marker,
                            child_profile=agent_profile,
                        )
                    over = delegation.tools_exceeding(caller_ceiling, local_ceiling)
                    if over:
                        raise DelegationCeilingError(
                            f"Delegation refused: the asserted caller_ceiling for terminal "
                            f"{remote_marker} grants {', '.join(over)} beyond that terminal's "
                            f"recorded ceiling [{', '.join(local_ceiling)}]; the recorded "
                            f"ceiling is authoritative.",
                            excess=over,
                            parent_id=remote_marker,
                            child_profile=agent_profile,
                        )
                    parent_profile_name = local_row.get("agent_profile")
                    bounding_id = remote_marker
            if caller_ceiling is not None:
                parent_ceiling = list(caller_ceiling)
        if parent_ceiling is not None:
            delegate_tools = delegation.bound_child(
                child_allowed_tools=allowed_tools,
                child_declared_ceiling=declared_ceiling,
                caller_ceiling=parent_ceiling,
                parent_id=bounding_id,
                parent_profile=parent_profile_name,
                child_profile=agent_profile,
            )
        else:
            # Operator-launched (cao launch, POST /sessions without a caller):
            # the operator is the authority and the profile's declaration stands.
            delegate_tools = declared_ceiling

        # Step 0d: install-time providers run the INSTALLED policy, not the list
        # this request resolved. For a create bounded by a RESTRICTED ceiling the
        # row must be the effective policy, so a Kiro agent file that grants more
        # than the row is refused here, before allocation, with the remedy. An
        # unrestricted delegator (ceiling ``*``) and operator launches keep the
        # launch-time warning instead: nothing the creator may not delegate can
        # leak there, and the launch prompt already says what runs.
        #
        # A Kiro helper has no installed file: its policy is the per-launch
        # file, checked against this launch's grant in stage B, bounded or not
        # (#1167 Phase 2).
        if (
            provider == ProviderType.KIRO_CLI.value
            and not helper
            and parent_ceiling is not None
            and "*" not in parent_ceiling
            and allowed_tools is not None
            and "*" not in allowed_tools
        ):
            from cli_agent_orchestrator.utils.tool_mapping import (
                CAO_CALLBACK_REFS,
                kiro_agent_tools,
                kiro_universal_tools,
            )

            installed = installed_kiro_tools(agent_profile)
            if installed is None:
                # No readable agent file with a `tools` list: on Kiro the installed
                # file IS the policy, so the server cannot say what this launch
                # would run. A bounded create fails closed here rather than
                # skipping the check. Kiro itself would NOT fail on a missing
                # agent: it starts its built-in kiro_default with every built-in
                # tool (#1074). Unbounded and operator launches are covered by
                # Step 1c's agent check and the provider's header identity check.
                raise InstalledPolicyExceedsAllowlistError(
                    f"Delegation refused: no installed Kiro agent file with a `tools` list "
                    f"was found for '{agent_profile}', so the policy this bounded launch "
                    f"would run cannot be compared with the bounded allowlist "
                    f"[{', '.join(allowed_tools)}] this terminal is allowed to run with. "
                    f"Remedy: `cao install {agent_profile} --provider kiro_cli`, then retry.",
                    parent_id=bounding_id,
                    child_profile=agent_profile,
                )
            else:
                # A v3-enabled install's universal file lists v3 tool ids next
                # to the v2 names, so it is compared with the universal map, or
                # those ids would read as wider than the row (#1167).
                permitted = set(
                    kiro_universal_tools(allowed_tools)
                    if installed_kiro_agent_is_universal(agent_profile)
                    else kiro_agent_tools(allowed_tools)
                )
                # The callback references a Kiro install adds are not wider: the
                # tool gate allows those tools to every bound terminal.
                wider = [
                    tool
                    for tool in installed
                    if tool not in permitted and tool not in CAO_CALLBACK_REFS
                ]
                if wider:
                    raise InstalledPolicyExceedsAllowlistError(
                        f"Delegation refused: the installed Kiro agent '{agent_profile}' "
                        f"grants {', '.join(wider)} beyond the bounded allowlist "
                        f"[{', '.join(allowed_tools)}] this terminal is allowed to run with; "
                        f"Kiro enforces the installed file, so the launch would exceed the "
                        f"creator's delegation ceiling. Remedy: reinstall the profile with "
                        f"the narrower policy (`cao install {agent_profile} --provider "
                        f"kiro_cli` after setting allowedTools), or launch it without an "
                        f"allowed_tools override.",
                        excess=wider,
                        parent_id=bounding_id,
                        child_profile=agent_profile,
                    )

        # Same rule for OpenCode, the other install-time provider: the launch
        # runs the installed ``permission:`` block, so under a restricted ceiling
        # a block that allows a tool the bounded allowlist does not is refused.
        if (
            provider == ProviderType.OPENCODE_CLI.value
            and parent_ceiling is not None
            and "*" not in parent_ceiling
            and allowed_tools is not None
            and "*" not in allowed_tools
        ):
            from cli_agent_orchestrator.providers import opencode_cli
            from cli_agent_orchestrator.utils.opencode_permissions import (
                ALL_OPENCODE_TOOLS,
                cao_tools_to_opencode_permission,
            )

            installed_permission = installed_opencode_permission(
                agent_profile, opencode_cli.OPENCODE_CONFIG_DIR / "agents"
            )
            if installed_permission is None:
                # No readable agent file with a dict `permission:` block: on
                # OpenCode the installed file IS the policy, so the server
                # cannot say what this launch would run. A bounded create
                # fails closed here rather than skipping the check, mirroring
                # the Kiro branch above.
                raise InstalledPolicyExceedsAllowlistError(
                    f"Delegation refused: no installed OpenCode agent file with a "
                    f"`permission:` block was found for '{agent_profile}', so the policy "
                    f"this bounded launch would run cannot be compared with the bounded "
                    f"allowlist [{', '.join(allowed_tools)}] this terminal is allowed to "
                    f"run with. Remedy: `cao install {agent_profile} --provider "
                    f"opencode_cli`, then retry.",
                    parent_id=bounding_id,
                    child_profile=agent_profile,
                )
            else:
                bounded = cao_tools_to_opencode_permission(allowed_tools)
                # Iterate the full vocabulary, not installed_permission's own keys:
                # OpenCode treats an omitted tool as allowed, so a `{}` or partial
                # block (e.g. only `read: allow`) must be read as allowing every
                # tool it does not explicitly deny.
                wider = sorted(
                    tool
                    for tool in ALL_OPENCODE_TOOLS
                    if installed_permission.get(tool) != "deny" and bounded.get(tool) != "allow"
                )
                if wider:
                    raise InstalledPolicyExceedsAllowlistError(
                        f"Delegation refused: the installed OpenCode agent '{agent_profile}' "
                        f"allows {', '.join(wider)} beyond the bounded allowlist "
                        f"[{', '.join(allowed_tools)}] this terminal is allowed to run with; "
                        f"OpenCode enforces the installed permission block, so the launch "
                        f"would exceed the creator's delegation ceiling. Remedy: reinstall the "
                        f"profile with the narrower policy (`cao install {agent_profile} "
                        f"--provider opencode_cli` after setting allowedTools), or launch it "
                        f"without an allowed_tools override.",
                        excess=wider,
                        parent_id=bounding_id,
                        child_profile=agent_profile,
                    )

        # Step 1: Generate unique identifiers
        terminal_id = _allocate_terminal_id()
        # Registered BEFORE the row (and this key's mapping) can be committed,
        # so there is no window in which a replay finds the row but no waiter.
        if idempotency_key and not defer_init:
            sync_init_waiter = _SyncInitWaiter()
            _pending_sync_inits[terminal_id] = sync_init_waiter
        if source is agent_profiles.ProfileSource.EPHEMERAL:
            from cli_agent_orchestrator.services.script_runner import script_step_of

            ephemeral_service.bind_ephemeral_agent(
                agent_profile,
                terminal_id,
                caller_id,
                requested_provider,
                claim_id,
                allowed_tools,
                idempotency_key,
                launched_provider=provider,
                workflow_step=(script_step_of(env_vars) if env_vars is not None else None),
            )
            ephemeral_state.bound_terminal_id = terminal_id

        if not session_name:
            session_name = generate_session_name()

        window_name = generate_window_name(agent_profile)

        # Step 1b: Provision an isolated git worktree (issue #100, Phase 1) before
        # the tmux session/window below consumes `working_directory` -- the
        # worktree's own path REPLACES whatever `working_directory` was given
        # (explicit or caller-inherited), so the terminal always launches inside
        # its own isolated checkout rather than the shared one it would
        # otherwise have used.
        if use_worktree:
            # `find_repo_root`/`create_worktree` are synchronous `subprocess.run`
            # calls (a full worktree checkout can take seconds to tens of
            # seconds on a large repo); `create_terminal` is awaited directly on
            # the shared event loop, so running them in-line here would freeze
            # every other cao-server request (status monitor ticks, inbox
            # delivery, unrelated terminal calls) for the duration. Offload to a
            # thread, same posture as `delete_terminal`'s own blocking subprocess
            # work (see its `run_in_executor` call site in api/main.py).
            worktree_repo_root = await asyncio.to_thread(
                worktree_service.find_repo_root, working_directory or os.getcwd()
            )
            working_directory = await asyncio.to_thread(
                worktree_service.create_worktree, worktree_repo_root, terminal_id
            )

        # Resolve AFTER the worktree block, not before: when `use_worktree` is set
        # the block above REPLACES `working_directory` with the new worktree path,
        # so resolving earlier would both launch tmux in the pre-worktree directory
        # (defeating the isolation #100 provides) and persist that stale path as the
        # terminal's working_directory. This is the effective launch cwd either way.
        try:
            # The must-exist resolution every caller has always had, and the
            # one seam test harnesses stub (release_runtime maps a fictional
            # /workspace onto a tmp dir here).
            #
            # Who gets past a refusal here, exactly: only a caller that asked
            # for creation. ``create_working_directory`` is false by default
            # and false for every caller that does not set it, which includes
            # the MCP ``handoff`` and ``assign`` tools -- they POST to the two
            # create routes without the flag, so a path with a typo is still
            # refused here and the agent can correct it. The Web UI sets it.
            resolved_working_directory = _resolve_working_directory(working_directory)
        except ValueError as e:
            if working_directory is None:
                raise  # the server's own cwd, not a client error
            if not create_working_directory:
                # The caller supplied this path and did not ask for creation,
                # so the refusal is the caller's to correct. As a plain
                # ValueError it reached the generic arm of the two in-session
                # routes, whose 404 means "session not found"; the documented
                # answer is a 400 on every create route (PR #1036 review).
                raise WorkingDirectoryError(str(e)) from e
            # Refused as must-exist by an HTTP create endpoint (#724): the
            # operator may be pointing at a directory that does not exist yet.
            # Re-judge it with the SAME policy but allow_create: a missing
            # target is judged by its nearest existing ancestor (#345 D5), with
            # no side effects. A target that is blocked, or exists and is not a
            # directory, is refused again right here with the policy's own
            # wording, now as WorkingDirectoryError (a 400 on the terminal
            # endpoint, not its ValueError-means-404). The mkdir itself waits
            # until the locked section below has passed the duplicate-session /
            # session-not-found checks, so a rejected request leaves no
            # directory behind.
            resolved_working_directory = validate_working_directory(working_directory)

        # Step 1c: a Kiro launch must name an agent kiro-cli will load. kiro-cli
        # does not refuse an unknown --agent; it starts its built-in kiro_default
        # with every built-in tool (#1074). Refused here, before any window or
        # row exists, like a workspace agent of the same name, which would win
        # (#1130). The provider re-checks the header before any task is typed.
        # Provisional (#1074): installed launches refuse rather than warn.
        #
        # A Kiro helper replaces this check (#1167 Phase 2): it has no installed
        # file, and Kiro reads its agents from the per-launch home. Stage B
        # prepares that home instead, after bind and before the window.
        if provider == ProviderType.KIRO_CLI.value and kiro_helper is not None:
            assert profile is not None and allowed_tools is not None
            assert kiro_v3_admission is not None
            kiro_launch = await asyncio.to_thread(
                _prepare_kiro_launch,
                agent_profile,
                caller_id,
                profile,
                allowed_tools,
                terminal_id,
                resolved_working_directory,
                kiro_helper[0],
                kiro_helper[1],
                launch_model,
                launch_effort,
                capabilities.version,
                kiro_v3_admission.schema,
                borrowed_schema_version=kiro_v3_admission.borrowed_schema_version,
            )
            ephemeral_state.kiro_home = kiro_launch.home
        elif provider == ProviderType.KIRO_CLI.value:
            # A window joining an existing session launches with the session env
            # under the per-launch env (Step 3c), so a forwarded KIRO_HOME there
            # counts here too. Off the loop: a miss parses every agent file.
            check_env = (
                env_vars if new_session else {**get_session_env(session_name), **(env_vars or {})}
            )
            if kiro_v3_admission is not None:
                # #1167: from the same cwd and env, a v3 launch needs the default
                # Kiro home, an installed agent file that passes the validator
                # for this launch's grant, and a workspace whose .kiro/ v3 would
                # not load as configuration. It covers the v2 check below.
                from cli_agent_orchestrator.services import install_service

                await asyncio.to_thread(
                    require_kiro_v3_launchable,
                    agent_profile,
                    resolved_working_directory,
                    check_env,
                    list(allowed_tools or []),
                    kiro_v3_admission.schema,
                    Path(install_service.KIRO_AGENTS_DIR),
                )
            else:
                await asyncio.to_thread(
                    require_kiro_agent_resolves,
                    agent_profile,
                    resolved_working_directory,
                    check_env,
                )

        # Normalize the session name BEFORE anything keys off it: the lifecycle
        # lock below is per session NAME, so it must be taken on the SAME string
        # the tmux create and the registry row use, or a create and a teardown of
        # what is really one session would take two different locks.
        if new_session and not session_name.startswith(SESSION_PREFIX):
            # Ensure session name has the CAO prefix for identification
            session_name = f"{SESSION_PREFIX}{session_name}"

        # Step 3: Build a runtime skill catalog only for providers that consume
        # it at launch time (see RUNTIME_SKILL_PROMPT_PROVIDERS).
        skill_prompt = (
            build_skill_catalog(profile.skills if profile else None)
            if provider in RUNTIME_SKILL_PROMPT_PROVIDERS
            else None
        )

        # Step 3b: Soft-enforcement guard: kimi_cli/codex have NO native tool-blocking
        # mechanism (kimi runs --yolo; restrictions are prompt-level text
        # only), so a restricted policy on them is advisory, not enforced.
        # Surface that loudly at launch so operators route restricted or
        # write-capable roles to hard-enforcement providers instead.
        if (
            provider in SOFT_ENFORCEMENT_PROVIDERS
            and allowed_tools is not None
            and "*" not in allowed_tools
        ):
            logger.warning(
                f"Terminal {terminal_id}: provider '{provider}' cannot enforce tool "
                f"restrictions ({enforcement_for(provider)} enforcement) but profile "
                f"'{agent_profile}' requests {allowed_tools}. Treat this worker as "
                f"unrestricted; for enforced restrictions use one of: "
                f"{', '.join(native_providers())}."
            )
        elif (
            provider == ProviderType.KIRO_CLI.value
            and kiro_launch is None
            and agent_profile
            and kiro_install_predates_native_enforcement(agent_profile, allowed_tools)
        ):
            # Kiro enforces the installed agent JSON's `tools`. A file written
            # before CAO put the policy there still says ["*"], so the
            # restriction this request carries is not what the agent runs with.
            logger.warning(
                f"Terminal {terminal_id}: the installed Kiro agent '{agent_profile}' has "
                f'tools ["*"]; it predates native enforcement, so the requested '
                f"restriction {allowed_tools} is NOT applied. Treat this worker as "
                f"unrestricted until `cao install {agent_profile} --provider kiro_cli` is re-run."
            )

        # Step 6 inputs: the provider is created and registered inside the
        # critical section below (#1458) and initialized after it.
        # This starts the agent (e.g., runs "kiro-cli chat --agent developer").
        # Only runtime-prompt providers (Claude Code, Codex, Kimi) receive
        # the skill catalog here; Kiro (skill:// resources) and OpenCode
        # (OPENCODE_CONFIG_DIR/skills symlink) discover skills natively;
        # Copilot gets the catalog baked at install time.
        #
        # Issue #1082 (provisional): a fresh (non-resume) Claude Code launch
        # gets a CAO-generated session id, stored on the launch record so a
        # later usage adapter can join provider-native session logs to this
        # terminal without CAO reading any transcript itself. Only Claude Code
        # exposes a caller-chosen session id today; every other provider's
        # stored id stays None.
        fresh_claude_session_id: Optional[str] = (
            str(uuid.uuid4())
            if provider == ProviderType.CLAUDE_CODE.value and not resume_session_id
            else None
        )
        # Only a Kiro helper passes its launch, and only a Claude Code helper the
        # ephemeral flag, so every other call is unchanged. The flag is the bind
        # above, the fact that marks this terminal ephemeral, never the profile
        # text, and it keys on the provider that actually runs.
        provider_launch_options: dict[str, Any] = (
            {"kiro_launch": kiro_launch} if kiro_launch is not None else {}
        )
        if (
            provider == ProviderType.CLAUDE_CODE.value
            and ephemeral_state.bound_terminal_id == terminal_id
        ):
            provider_launch_options["ephemeral"] = True
        if stop_hook_workplace is not None:
            provider_launch_options["stop_hook_workplace"] = stop_hook_workplace

        # Step 3c: Create the tmux session/window and its registry row as ONE
        # atomic step, under the per-session-name lifecycle lock (#498). This
        # merges what used to be two separate steps -- the tmux create and the
        # metadata persist -- precisely because they must become visible together.
        #
        # Note that everything above is already outside the lock by
        # construction: profile load, Kiro engine resolution, tool-policy
        # resolution and worktree provisioning are either pure reads or concern
        # no session state, so the critical section stays down to the tmux +
        # registry writes that actually have to be atomic against a concurrent
        # teardown. That also lets the registry row be written exactly once, with
        # its final allowed_tools and engine, inside the section.
        #
        # Why locked: without mutual exclusion a concurrent delete_session for
        # the same name interleaves arbitrarily -- the teardown can decide the
        # name is dead and then kill the session this call just created, or
        # sweep between the tmux create and the row write, leaving one store
        # holding state the other doesn't know about. Serializing per NAME (not
        # globally) leaves creates of DIFFERENT sessions fully concurrent.
        #
        # Why on a worker thread: the lock is a threading primitive (the only
        # kind reachable from both this coroutine and the synchronous teardown
        # the API runs via to_thread -- see services/session_lock.py). Acquiring
        # it directly here would block the EVENT LOOP for as long as a
        # concurrent teardown of this name holds it (its tmux kill-verify poll
        # and per-terminal FIFO joins are each seconds), freezing every other
        # request. Off-loop, only this worker thread waits.
        #
        # Why the section ends here: provider.initialize() below can take tens
        # of seconds, and a teardown of this name must never queue behind an
        # agent launch. Everything inside is short, synchronous state mutation.

        # Set by the critical section: the registered provider, or the error a
        # registration step raised (re-raised below so the ordinary rollback runs).
        registered_provider: Any = None
        registration_error: Optional[Exception] = None
        deferred_delete_on_failure: bool | None = None
        session_incarnation_id: str | None = None

        role_labels = _role_labels(agent_profile, caller_id)
        # Data Foundation P0: the parent is resolved once, for both the
        # spawn_edges row and the terminal.created event below.
        spawn_edge = _resolve_spawn_parent(
            caller_id=caller_id,
            delegating_terminal_id=delegating_terminal_id,
            env_vars=env_vars,
            launched_from_terminal_id=launched_from_terminal_id,
            spawn_primitive=spawn_primitive,
            caller_ceiling=caller_ceiling,
            lineage_run_id=lineage_run_id,
        )
        launch_input = LaunchInput(
            launch_uid=launch_uid,
            target_kind=_known_launch_target_kind(_classify_launch_target_kind(source, env_vars)),
            provider_session_id=resume_session_id or fresh_claude_session_id,
            record_ids=launch_plan.record_ids if launch_plan is not None else (),
            spawn_edge=spawn_edge,
        )

        def _create_session_or_window_locked() -> Tuple[str, bool, bool]:
            """Runs under the lifecycle lock on a worker thread.

            Returns (window_name, session_created, window_created) -- the caller
            needs all three: create_window may rename the window, and the
            failure path keys its cleanup off which one this call created.

            A failure after the backend create RETURNS rolls that resource back
            HERE, still holding the lock, before re-raising: on return the tmux
            session/window and its registry row both exist, and on such a raise
            neither does. Without that the outer flags below would still be False
            (they are only assigned from a successful RETURN), the `except`
            cleanup would tear down nothing, and the failure would leave a live
            tmux session with no registry row -- the exact divergence #498 exists
            to eliminate. A "database is locked" OperationalError out of
            db_create_terminal is an ordinary outcome under CAO's concurrent
            writers, so this is a routine path, not a pathological one.

            NOT covered (pre-existing, and deliberately not claimed): a failure
            INSIDE the backend create itself, after it has already made the tmux
            resource but before it returns. `TmuxClient.create_session` lands the
            session at `server.new_session(...)` and only then reads
            `session.windows[0].name` -- a fresh list-windows fetch that can raise
            (IndexError, or its own `ValueError` when the name is None), with
            `create_window` shaped the same way. That leaks a session/window this
            closure never learns about, so the rollback below cannot fire. Same
            gap existed pre-#498, which set its flag only after the create
            returned. Closing it needs the guard to extend INTO the backend
            create; tracked separately.

            Why the rollback is INSIDE the lock rather than reported out to the
            outer cleanup path: the lock's entire purpose is that, for one
            session NAME, create and teardown are serialized so the name is
            never observable half-built. Rolling back after release would reopen
            that window -- between the release and the kill, another thread can
            acquire the name and legitimately succeed (a new_session=False
            create adding a window to what it sees as a live session, or a
            teardown plus a fresh new_session=True create rebuilding the name) --
            and the late kill would then destroy an incarnation this call does
            not own, leaving ITS row pointing at nothing. Under the lock the
            name goes free -> free with no observable intermediate state.
            """
            nonlocal deferred_delete_on_failure, session_incarnation_id, created_terminal_facts
            nonlocal registered_provider, registration_error
            assert session_name is not None  # narrowed by the caller
            with session_lifecycle_lock(session_name):
                if new_session:
                    # Prevent duplicate sessions
                    if get_backend().session_exists(session_name):
                        raise ValueError(f"Session '{session_name}' already exists")

                    _clear_stale_session_state(session_name)

                    session_incarnation_id = uuid.uuid4().hex

                    if create_working_directory:
                        # Point of use (#724): every check that can refuse this
                        # request has passed, so creating the operator's
                        # directory now cannot leave an orphan behind.
                        ensure_working_directory(resolved_working_directory)

                    # Create new tmux session with initial window
                    effective_env = dict(env_vars or {})
                    _add_kiro_home_to_window_env(effective_env, kiro_launch)
                    get_backend().create_session(
                        session_name,
                        window_name,
                        terminal_id,
                        resolved_working_directory,
                        extra_env=effective_env or None,
                        extra_labels=role_labels,
                    )
                    created_window_name = window_name
                    created_session, created_window = True, False
                else:
                    # Add window to existing session. Same lock, same reason: a
                    # window added mid-teardown would otherwise survive the
                    # session kill (or its row would be swept while the window
                    # lives on).
                    if not get_backend().session_exists(session_name):
                        raise ValueError(f"Session '{session_name}' not found")
                    # Resolve the durable logical session generation before
                    # creating a new backend object. Old retained tombstones may
                    # share this reusable label but cannot define the current
                    # incarnation.
                    session_incarnation_id = _resolve_existing_session_incarnation_locked(
                        session_name
                    )
                    # Merge explicit per-step env_vars over the persisted session
                    # env (per-step wins on conflict): workflow routing ids like
                    # CAO_WORKFLOW_RUN_ID must reach the window even when it
                    # joins an existing session (issue #408).
                    effective_env = {**get_session_env(session_name), **(env_vars or {})}
                    _add_kiro_home_to_window_env(effective_env, kiro_launch)
                    if create_working_directory:
                        # Point of use, as in the new-session branch above.
                        ensure_working_directory(resolved_working_directory)
                    created_window_name = get_backend().create_window(
                        session_name,
                        window_name,
                        terminal_id,
                        resolved_working_directory,
                        extra_env=effective_env,
                        extra_labels=role_labels,
                    )
                    created_session, created_window = False, True

                if defer_init:
                    deferred_delete_on_failure = _deferred_failure_delete_from_creation(
                        caller_id, effective_env
                    )
                    if deferred_delete_on_failure is False:
                        # Restart recovery may be retried after server startup.
                        # Fence this external-owner row BEFORE it becomes
                        # visible in SQLite so a concurrent recovery pass never
                        # mistakes this process's live initialization for a
                        # crash-stranded row from the previous process.
                        _mark_deferred_init_external_owner_active(terminal_id)
                if provider == ProviderType.KIRO_CLI.value:
                    # Same fence, both paths (#1074): the row becomes visible
                    # reading identity_verified=False, and until this process
                    # records the check (or the init ends) an input to it is
                    # refused as pending, not as failed. The id was already
                    # allocated and checked against live and retained records
                    # (Step 1, #1088), so this never marks a candidate the
                    # allocator rejects, nor one another terminal still holds.
                    _mark_identity_check_in_flight(terminal_id)

                # From here the backend resource EXISTS, so every remaining step
                # is guarded: on failure the resource is rolled back under this
                # same lock before the exception leaves the closure. See the
                # docstring for why the rollback belongs here and not in the
                # caller's `except`.
                try:
                    if created_session:
                        _keep_kiro_home_out_of_session(session_name, kiro_launch)
                        _keep_terminal_id_out_of_session(session_name, terminal_id)
                        # Drop rows a previous incarnation of this session name
                        # left behind. Inside the lock, so it can never race the
                        # row write of a concurrent create for the same name.
                        _purge_stale_session_rows_for_recreate(session_name)

                        if env_vars:
                            # Persist forwarded env only after the tmux session
                            # actually exists; rolled back below if a later step
                            # tears the session down again.
                            set_session_env(session_name, env_vars)

                    # Persist the registry row INSIDE the critical section so the
                    # tmux session/window and its row become visible together. A
                    # teardown that observes the new tmux state is then guaranteed
                    # to also observe the row, instead of killing a session whose
                    # row it cannot see and leaving it orphaned. The row carries
                    # the launch policy already resolved above (allowed_tools,
                    # engine), so API reads and snapshots report what was actually
                    # launched.
                    created_terminal_facts = db_create_terminal(
                        terminal_id,
                        session_name,
                        created_window_name,
                        provider,
                        agent_profile,
                        allowed_tools,
                        model=launch_model,
                        model_honored=model_honored,
                        caller_id=caller_id,
                        engine=resolved_engine.value if resolved_engine is not None else None,
                        group=group,
                        metadata=metadata,
                        description=description,
                        working_directory=resolved_working_directory,
                        deferred_init_external_owner=bool(
                            defer_init and deferred_delete_on_failure is False
                        ),
                        session_incarnation_id=session_incarnation_id,
                        idempotency_key=storage_key,
                        request_fingerprint=request_fingerprint,
                        new_session_incarnation=created_session,
                        delegate_tools=delegate_tools,
                        # Written False with every Kiro row, in this same INSERT
                        # (#1074): no write is needed later to refuse input to a
                        # pane whose identity check never passed. Other providers
                        # store NULL.
                        identity_verified=(
                            False if provider == ProviderType.KIRO_CLI.value else None
                        ),
                        # The initial message is ACCEPTED the moment this row is
                        # visible, so its outcome starts life as pending in the same
                        # transaction (#566): a restart between here and the deferred
                        # task's first write leaves a row the startup sweep can settle,
                        # never one a client waits on forever.
                        **(
                            {"initial_delivery": {"state": "pending"}}
                            if defer_init and initial_message
                            else {}
                        ),
                        # The launch record is part of the same INSERT transaction, so
                        # no agent CLI ever runs without one: if it cannot be written,
                        # the launch stops here.
                        launch=launch_input,
                    )
                except BaseException as exc:
                    _clear_deferred_init_external_owner_active(terminal_id)
                    _clear_identity_check_in_flight(terminal_id)
                    _roll_back_backend_create_locked(
                        session_name,
                        created_window_name,
                        created_session=created_session,
                    )
                    if isinstance(exc, SQLAlchemyError):
                        raise LaunchNotSavedError(
                            "CAO could not save this launch in its database, so it did not "
                            f"start the agent: {getattr(exc, 'orig', None) or exc}"
                        ) from exc
                    raise
                # Steps 4/5/6: register the FIFO reader and the provider while
                # STILL holding the lock that made the row visible (#1458). They
                # used to run after the lock was released, so a same-name
                # ``delete_session`` that had been waiting on it could run in the
                # gap: it saw the new row, stopped a reader and cleaned up a
                # provider that did not exist yet, and returned, after which the
                # create registered both for a row that was gone. Held across,
                # the teardown waits for the registrations and then dismantles
                # them. Only registration is under the lock (reader thread
                # start, pipe-pane attach, one key, a provider constructor);
                # ``provider.initialize()``, which can take tens of seconds, runs
                # after release, so a teardown never queues behind an agent
                # launch.
                try:
                    # Step 4/5: Set up the FIFO event-driven output pipeline for
                    # pipe-pane backends (tmux). Event-inbox backends (herdr)
                    # deliver via their own socket events and their pipe_pane is
                    # a no-op, so skip the FIFO there and rely on the herdr inbox
                    # registration below.
                    if not get_backend().supports_event_inbox():
                        # Reader first, then pipe-pane, with the liveness watchdog
                        # (#388). The helper stops the reader again if pipe-pane
                        # raises, and the error then reaches the handler below.
                        attach_output_pipeline(terminal_id, session_name, created_window_name)

                        # Nudge the shell so it re-renders its prompt AFTER pipe-pane attaches.
                        # pipe-pane only captures output produced after it starts; on a fast
                        # shell the initial prompt is drawn before the pipe attaches, leaving
                        # the StatusMonitor buffer empty so wait_for_shell() times out. A bare
                        # Enter produces a fresh prompt line that flows through the pipe.
                        get_backend().send_special_key(session_name, created_window_name, "Enter")

                    registered_provider = provider_manager.create_provider(
                        provider,
                        terminal_id,
                        session_name,
                        created_window_name,
                        agent_profile,
                        allowed_tools,
                        skill_prompt=skill_prompt,
                        model=launch_model,
                        effort=launch_effort,
                        engine=resolved_engine,
                        resume_session_id=resume_session_id,
                        session_id=fresh_claude_session_id,
                        **provider_launch_options,
                    )
                except Exception as exc:
                    # Hand the failure out with the created-flags, so the caller
                    # re-raises it into the same rollback
                    # (``_roll_back_failed_create``) that handled a registration
                    # failure before this step moved under the lock.
                    registration_error = exc
                return created_window_name, created_session, created_window

        # The worker is UN-CANCELLABLE once dispatched: cancelling this await
        # detaches only the awaiter, while the thread proceeds to take the
        # lifecycle lock, create the backend session/window, and commit the
        # registry row — into the void. CancelledError is a BaseException, so
        # the `except Exception` cleanup below never sees it, and the outer
        # created-flags are still False so it would tear down nothing anyway:
        # a live session + row with no FIFO, no provider, and no caller that
        # knows the terminal exists — the exact divergence #498 eliminates.
        # So shield the worker, and on cancellation hand its outcome to a
        # compensator that rolls back whatever it built (under the lifecycle
        # lock) before letting the cancellation continue.
        create_worker = asyncio.ensure_future(asyncio.to_thread(_create_session_or_window_locked))
        try:
            window_name, session_created, window_created = await asyncio.shield(create_worker)
            rollback_window_name = window_name
            if registration_error is not None:
                raise registration_error
        except asyncio.CancelledError:
            if not create_worker.cancelled():
                compensator = asyncio.ensure_future(
                    _finish_and_roll_back_cancelled_create(
                        create_worker, session_name, terminal_id, launch_uid
                    )
                )
                try:
                    await asyncio.shield(compensator)
                except asyncio.CancelledError:
                    # A repeat cancellation landed while the compensator ran;
                    # the shielded task still completes on the loop. The
                    # ORIGINAL cancellation is re-raised below either way.
                    pass
            _clear_deferred_init_external_owner_active(terminal_id)
            _clear_identity_check_in_flight(terminal_id)
            raise

        # Not before the row exists: a record without one is taken as ended. Nobody waits for it.
        # Claude Code registers its own launch in ``initialize``.
        if provider != ProviderType.CLAUDE_CODE.value:
            asyncio.get_running_loop().run_in_executor(
                None, telemetry_launch.note_unsupported, terminal_id, provider, agent_profile
            )

        # Steps 4/5/6 (the FIFO reader, pipe-pane and the provider registration)
        # already ran under the lifecycle lock, inside the critical section above
        # (#1458). Only ``provider.initialize()`` is left outside it.
        provider_instance = registered_provider

        # Interactive prompt-capable providers have no CAO first message, so
        # inject memory through their launch prompt. Resolve after the locked
        # section: context lookup can involve a remote owner and must not run
        # while the session lifecycle lock is held. Initialization
        # has not started yet, so updating the prompt here still precedes command
        # construction. Immediate orchestrated launches retain the task-aware
        # first-message path (and workflow frozen-memory semantics).
        if (
            inject_memory_at_start
            and provider in RUNTIME_SKILL_PROMPT_PROVIDERS
            and initial_message is None
        ):
            provider_instance._skill_prompt = await asyncio.to_thread(
                _memory_start_prompt, skill_prompt, terminal_id
            )

        memory_briefing = None
        if memory_pack is not None:
            from cli_agent_orchestrator.services.memory_briefing import attach_briefing

            memory_briefing = await attach_briefing(terminal_id, memory_pack)

        # The provider owns the helper's home now: its cleanup removes it.
        ephemeral_state.kiro_home = None

        # Deferred-init path: return fast so callers (e.g. MCP assign) do not
        # block on `provider.initialize()`. The remaining initialize + input
        # send runs as a background task, so two concurrent assigns can each
        # kick off their init in parallel. Kiro-cli 2.11's per-tool client
        # timeout (~120s observed) previously cancelled assign RPCs when init
        # took long enough to push the round-trip past that cap; deferring init
        # keeps the tool call under 2s.
        if defer_init:
            shell_command = None  # unknown until initialize() runs
            launch_options: dict[str, Any] = (
                {"launch_plan": launch_plan} if launch_plan is not None else {}
            )
            # Freeze lifecycle ownership while creation inputs are still in
            # hand. A deferred failure may coincide with a database outage, so
            # deciding who owns teardown by re-reading the terminal row later
            # is not reliable enough. Cross-node callback ownership is likewise
            # explicit in the launch env at this point.
            assert deferred_delete_on_failure is not None
            deferred_task = _schedule_deferred_init(
                provider_instance,
                terminal_id,
                initial_message,
                initial_message_orchestration_type,
                registry,
                initial_caller_id=caller_id,
                delete_on_failure=deferred_delete_on_failure,
                provider=provider,
                launch_uid=launch_uid,
                **launch_options,
            )
            # A handful of unit/integration seams patch the private scheduler
            # with a non-Task mock. Production always returns an asyncio.Task;
            # if the seam replaced it, release the pre-insert fences here so one
            # test cannot leak process-local recovery state into another.
            if not isinstance(deferred_task, asyncio.Task):
                _clear_identity_check_in_flight(terminal_id)
                if deferred_delete_on_failure is False:
                    _clear_deferred_init_external_owner_active(terminal_id)
        else:
            try:
                await provider_instance.initialize()
                if provider == ProviderType.KIRO_CLI.value:
                    # Before the create returns and before anything else is
                    # written for it: the row reads False until this succeeds,
                    # and a failure here fails the create (#1074).
                    await _record_kiro_identity_verified(terminal_id, provider_instance)
                    await _audit_kiro_attestation(terminal_id, provider_instance)
                confirm_launch_started(launch_uid)
            finally:
                # Init has ended in this process, verified or not: any later
                # refusal of an unverified row is permanent.
                _clear_identity_check_in_flight(terminal_id)

            # Persist shell_command baseline if the provider captured one
            shell_command = provider_instance.shell_baseline
            if not isinstance(shell_command, str):
                shell_command = None
            if shell_command:
                update_terminal_shell_command(terminal_id, shell_command)
            runtime_variant = getattr(provider_instance, "runtime_variant", None)
            if isinstance(runtime_variant, str) and runtime_variant:
                update_terminal_provider_variant(terminal_id, runtime_variant)

        # Build and return the Terminal object. In the deferred-init path the
        # provider is still initializing on a background task, so the terminal
        # is NOT ready for input yet — report UNKNOWN (not IDLE) so a client
        # can't mistake it for ready and send input early. Callers poll
        # GET /terminals/{id} for the live status once init completes. The
        # synchronous path has already reached IDLE by here.
        initial_status = TerminalStatus.UNKNOWN if defer_init else TerminalStatus.IDLE
        terminal = Terminal(
            id=terminal_id,
            name=window_name,
            provider=ProviderType(provider),
            session_name=session_name,
            agent_profile=agent_profile,
            model=launch_model,
            model_honored=model_honored,
            ephemeral=(
                isinstance(created_terminal_facts, dict)
                and created_terminal_facts.get("ephemeral") is True
            ),
            caller_id=caller_id,
            allowed_tools=allowed_tools,
            delegate_tools=delegate_tools,
            engine=resolved_engine,
            shell_command=shell_command,
            group=group,
            metadata=metadata,
            description=description,
            deferred_init_failure=None,
            session_incarnation_id=session_incarnation_id,
            launch_uid=launch_uid,
            # What the row holds when this returns (#1131): a synchronous Kiro
            # create gets here only after its passed check was recorded; a
            # deferred one was inserted False and is still being checked. Other
            # providers store NULL. A deferred check that passes meanwhile shows
            # on the next GET /terminals/{id}.
            identity_verified=(
                (not defer_init) if provider == ProviderType.KIRO_CLI.value else None
            ),
            memory_briefing=memory_briefing,
            status=initial_status,
            last_active=datetime.now(timezone.utc),
            launch_notes=(
                kiro_v3_admission.launch_notes if kiro_v3_admission is not None else None
            ),
        )

        logger.info(
            f"Created terminal: {terminal_id} in session: {session_name} (new_session={new_session})"
            f"{' ephemeral=true' if terminal.ephemeral else ''}"
        )
        from cli_agent_orchestrator.services.event_store import emit

        if new_session:
            emit("session.created", subject_type="session", subject_id=session_name, payload={})
        emit(
            "terminal.created",
            subject_type="terminal",
            subject_id=terminal_id,
            payload={
                "provider": provider,
                "agent_profile": terminal.agent_profile,
                "caller_id": caller_id,
                "parent": _terminal_parent_payload(spawn_edge),
            },
        )
        from cli_agent_orchestrator.services import workflow_journal

        workflow_run_id = (env_vars or {}).get("CAO_WORKFLOW_RUN_ID")
        frozen_memory_only = False
        if workflow_run_id:
            try:
                run_row = await asyncio.to_thread(workflow_journal.get_run, workflow_run_id)
                if run_row is None:
                    from cli_agent_orchestrator.services.workflow_service import run_registry

                    frozen_memory_only = (
                        getattr(run_registry.get(workflow_run_id), "tier", None) == "script"
                    )
                else:
                    frozen_memory_only = run_row.tier == "script"
            except Exception:  # noqa: BLE001
                frozen_memory_only = True
        dispatch_plugin_event(
            registry,
            "post_create_terminal",
            PostCreateTerminalEvent(
                session_id=terminal.session_name,
                terminal_id=terminal.id,
                agent_name=terminal.agent_profile,
                provider=provider,
                frozen_memory_only=frozen_memory_only,
            ),
        )

        # Register with herdr inbox service for message delivery
        svc = get_herdr_inbox_service()
        if svc:
            try:
                pane_id = get_backend().get_pane_id(terminal_id, session_name, window_name)
                is_kiro = provider == ProviderType.KIRO_CLI.value
                svc.register_terminal(terminal_id, pane_id, is_kiro)
            except Exception as e:
                logger.warning(f"Failed to register terminal {terminal_id} with herdr inbox: {e}")
        _bind_decision_launch(
            launch_plan,
            terminal_id=terminal.id,
            model=launch_model,
            honored=model_honored,
            launch_status="launched",
            not_honored=decision_not_honored,
        )
        if sync_init_waiter is not None:
            sync_init_waiter.settle()
        if memory_pack is not None:
            from cli_agent_orchestrator.services.memory_briefing import persist_briefing_record

            try:
                persist_briefing_record(terminal_id)
            except Exception:
                logger.warning(
                    "Failed to persist worker briefing audit for terminal %s",
                    terminal_id,
                    exc_info=True,
                )
        return terminal

    except Exception as e:
        if terminal_id is not None:
            from cli_agent_orchestrator.services.memory_briefing import discard_briefing_block

            discard_briefing_block(terminal_id)
        # A delegation-ceiling refusal (#948, Steps 0c/0d) is raised before
        # anything is allocated: the launch was refused, not attempted.
        _bind_decision_launch(
            launch_plan,
            launch_status=(
                "not_launched" if isinstance(e, DelegationCeilingError) else "launch_failed"
            ),
        )
        if not isinstance(e, ephemeral_service.EphemeralPolicyError):
            logger.error(f"Failed to create terminal {terminal_id} (launch {launch_uid}): {e}")
        # Everything this call built is torn down by ONE owned operation
        # (``_roll_back_failed_create``) on ONE worker thread, and the await
        # is not cancellable: if the create request is cancelled while the
        # rollback waits on the lifecycle lock, the cleanup still runs to the
        # end and the cancellation is re-raised afterwards. Before this the
        # backend rollback was its own ``await`` inside this handler, so a
        # cancellation landing there unwound the handler with the row,
        # provider registration and worktree still in place.
        #
        # The waiter settles only once the rollback is done (issue #943), so a
        # replay that wakes on the failure sees whether the row was retained.
        try:
            await _await_uncancellable(
                _roll_back_failed_create,
                terminal_id,
                session_name,
                rollback_window_name,
                session_created=session_created,
                window_created=window_created,
                worktree_repo_root=worktree_repo_root,
                launch_uid=launch_uid,
            )
        finally:
            if sync_init_waiter is not None:
                sync_init_waiter.settle(e)
        raise
    except BaseException:
        if terminal_id is not None and memory_pack is not None:
            from cli_agent_orchestrator.services.memory_briefing import discard_briefing_block

            discard_briefing_block(terminal_id)
        raise
    finally:
        # Every exit, including cancellation, settles the waiter so no replay
        # can wait forever on a create that is no longer running.
        if sync_init_waiter is not None and terminal_id is not None:
            sync_init_waiter.settle(RuntimeError("terminal creation did not complete"))
            _pending_sync_inits.pop(terminal_id, None)


def _notify_cross_node_caller(terminal_id: str, session_name: str, message: str) -> bool:
    """Deliver a deferred-init failure to a CROSS-NODE supervisor, if one is recorded.

    A worker created remotely (assign with ``target_host``) has no local
    ``caller_id`` row — its supervisor's terminal lives on ANOTHER node. The
    creating supervisor injected ``CAO_CALLBACK_URL`` / ``CAO_CALLBACK_TERMINAL_ID``
    into the session env at creation time (persisted via ``set_session_env``),
    so read them back and POST the failure through that callback endpoint.
    Elastic workers use the authenticated broker gateway; ordinary remote
    workers call the supervisor directly. Best-effort; returns True only when
    the remote POST succeeded. Note the session-env store is process-local -
    after a cao-server restart the route is gone and this degrades to the
    log-only path.
    """
    try:
        session_env = get_session_env(session_name)
        callback_url = (session_env.get(CALLBACK_URL_ENV) or "").rstrip("/")
        callback_terminal_id = session_env.get(CALLBACK_TERMINAL_ID_ENV)
        if not callback_url or not callback_terminal_id:
            return False
        response = requests.post(
            f"{callback_url}/terminals/{callback_terminal_id}/inbox/messages",
            params={"sender_id": terminal_id, "message": message},
            headers=elastic_worker_gateway_headers() or None,
            timeout=CROSS_NODE_NOTIFY_TIMEOUT,
        )
        response.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001 — notification is best-effort
        logger.warning(
            "Deferred-init failure notify: cross-node delivery for worker %s failed: %s",
            terminal_id,
            exc,
        )
        return False


def _notify_elastic_terminal_ended(terminal_id: str) -> None:
    """Tell the broker that a one-shot worker terminal ended without completion."""
    worker_id = os.environ.get("CAO_ELASTIC_WORKER_ID", "").strip()
    broker_url = os.environ.get("CAO_ELASTIC_BROKER_URL", "").strip().rstrip("/")
    release_token = os.environ.get("CAO_ELASTIC_RELEASE_TOKEN", "").strip()
    if not worker_id or not broker_url or not release_token:
        return
    try:
        response = requests.post(
            f"{broker_url}/workers/{worker_id}/terminal-ended",
            json={"terminal_id": terminal_id},
            headers={"X-CAO-Release-Token": release_token},
            timeout=5.0,
        )
        # A completion or another teardown signal may already have released the
        # lease. In that case this notification is redundant.
        if response.status_code != 404:
            response.raise_for_status()
    except requests.RequestException as exc:
        logger.warning(
            "Could not report terminal %s ending for elastic worker %s: %s",
            terminal_id,
            worker_id,
            exc,
        )


def _refresh_waiting_labels_of(closed_edges: Iterable[DelegationEdge]) -> None:
    """Refresh ``cao.waiting`` of every caller whose edge was just closed.

    The import is local because ``delegation_callback_service`` imports this module.
    """
    from cli_agent_orchestrator.services import delegation_callback_service

    delegation_callback_service.refresh_waiting_labels(edge.caller_id for edge in closed_edges)


def _notify_caller_of_deferred_failure(
    terminal_id: str,
    message: str,
    registry: "PluginRegistry | None",
    delete_worker: bool,
) -> None:
    """Make a deferred-init failure observable to the supervisor that assigned
    the worker, then optionally tear the worker down.

    Runs in a worker thread (blocking DB + tmux I/O). The supervisor is the
    worker's ``caller_id``; we enqueue a PENDING inbox message to it so the
    failure surfaces as the supervisor's next input instead of leaving it to
    wait forever on a callback that will never come. When there is no LOCAL
    caller row, the worker may have been created by a CROSS-NODE supervisor
    (assign with ``target_host``) — in that case the failure is POSTed to the
    supervisor node recorded in the session's callback env (see
    ``_notify_cross_node_caller``). Every step is best-effort and
    independently guarded — a failure to notify must not prevent teardown,
    and a failure to tear down must not crash the background task.
    """
    caller_id = None
    session_name = None
    try:
        metadata = get_terminal_metadata(terminal_id)
        if metadata:
            caller_id = metadata.get("caller_id")
            session_name = metadata.get("tmux_session")
    except Exception as exc:  # noqa: BLE001 — notification is best-effort
        logger.warning(
            "Deferred-init failure notify: could not read metadata for %s: %s",
            terminal_id,
            exc,
        )

    if caller_id:
        try:
            # A notice CAO wrote: marked, so its own failure is not reported
            # back to the worker, which did not write it.
            create_inbox_message(
                sender_id=terminal_id,
                receiver_id=caller_id,
                message=message,
                is_system_notice=True,
            )
        except Exception as exc:  # noqa: BLE001 — best-effort
            logger.warning(
                "Deferred-init failure notify: could not enqueue inbox message to "
                "caller %s for worker %s: %s",
                caller_id,
                terminal_id,
                exc,
            )
    elif session_name and _notify_cross_node_caller(terminal_id, session_name, message):
        pass  # delivered to the cross-node supervisor's inbox
    else:
        logger.warning(
            "Deferred-init failure for %s has no caller_id to notify; failure is " "log-only.",
            terminal_id,
        )

    # The caller has just been told the worker failed. Close its edges here so
    # neither a forward nor a second worker-ended notice follows.
    try:
        closed = close_open_edges_for_terminal(terminal_id, EdgeState.WORKER_ENDED)
        _refresh_waiting_labels_of(closed)
    except Exception as exc:  # noqa: BLE001 - best-effort
        logger.warning("Deferred-init failure: could not close edges for %s: %s", terminal_id, exc)

    ephemeral_service.release(terminal_id, "launch_failed")
    if delete_worker:
        try:
            # Pass registry so post_kill_terminal hooks fire — parity with the
            # DELETE endpoint and agent_step teardown.
            delete_terminal(terminal_id, registry=registry, end_reason="launch_failed")
        except Exception as exc:  # noqa: BLE001 — teardown is best-effort
            logger.warning(
                "Deferred-init failure: teardown of worker %s failed (zombie "
                "window may remain): %s",
                terminal_id,
                exc,
            )
        # This process is PID 1 in an elastic worker pod, so deleting its tmux
        # terminal does not change the pod phase. Tell the broker explicitly or
        # the failed lease remains Ready until its completion timeout.
        _notify_elastic_terminal_ended(terminal_id)


def _sanitize_deferred_failure_message(message: str) -> str:
    """Bound/control-clean an error string before persisting it in terminal metadata."""

    message = str(message)[:_DEFERRED_INIT_FAILURE_SCAN_MAX]
    cleaned = "".join(
        ch
        for ch in message
        if (ch in {"\n", "\t"} or ord(ch) >= 32) and not 0xD800 <= ord(ch) <= 0xDFFF
    ).strip()
    return cleaned[:_DEFERRED_INIT_FAILURE_MESSAGE_MAX]


def _deferred_failure_fallback_path(terminal_id: str) -> Path:
    return TERMINAL_LOG_DIR / f"{terminal_id}{_DEFERRED_INIT_FAILURE_FALLBACK_SUFFIX}"


def _deferred_init_complete_fallback_path(terminal_id: str) -> Path:
    return TERMINAL_LOG_DIR / f"{terminal_id}{_DEFERRED_INIT_COMPLETE_FALLBACK_SUFFIX}"


def _fsync_parent_directory(path: Path) -> None:
    """Make an atomic rename durable across host crashes, not only process crashes."""

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(str(path.parent), flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_deferred_sidecar(target: Path, payload: bytes) -> None:
    """Publish a complete, fsynced sidecar; keep prior truth on a failed write."""

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            written = 0
            while written < len(payload):
                count = os.write(fd, payload[written:])
                if count <= 0:
                    raise OSError("short write while persisting deferred-init sidecar")
                written += count
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        if tmp.read_bytes() != payload:
            raise OSError("deferred-init sidecar bytes do not match the complete payload")
        os.replace(tmp, target)
        os.chmod(target, 0o600)
        _fsync_parent_directory(target)
    finally:
        tmp.unlink(missing_ok=True)


def _write_deferred_failure_fallback(terminal_id: str, failure: dict[str, Any]) -> bool:
    """Atomically persist deferred failure outside SQLite as a last-resort tombstone."""

    try:
        target = _deferred_failure_fallback_path(terminal_id)
        payload = json.dumps(failure, ensure_ascii=False, sort_keys=True).encode("utf-8")
        _write_deferred_sidecar(target, payload)
        return True
    except Exception as exc:  # noqa: BLE001 — fallback is best-effort but explicit
        logger.error("Could not persist deferred-init fallback for %s: %s", terminal_id, exc)
        return False


def _publish_deferred_failure_fallback(terminal_id: str, failure: dict[str, Any]) -> bool:
    """Publish a failure sidecar only while its terminal row is not proven gone.

    The existence check and atomic sidecar rename share the same lock as
    ``delete_terminal_row``. A concurrent DELETE therefore orders either before
    this function (row missing => no new sidecar) or after it (DELETE removes
    the just-published sidecar). A transient DB read failure is not proof that
    the row disappeared, so fail toward publishing the external-owner evidence.
    """

    with _DEFERRED_INIT_SIDECAR_LOCK:
        try:
            if get_terminal_metadata(terminal_id) is None:
                return False
        except Exception:  # noqa: BLE001 — DB outage is why this fallback exists
            pass
        return _write_deferred_failure_fallback(terminal_id, failure)


def _read_deferred_failure_fallback(terminal_id: str) -> dict[str, Any] | None:
    try:
        path = _deferred_failure_fallback_path(terminal_id)
        raw = path.read_bytes()
        # Refuse an unexpectedly large/corrupt fallback before JSON allocation.
        if len(raw) > 65536:
            return None
        value = json.loads(raw.decode("utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def get_deferred_init_failure(terminal_id: str, candidate: Any = None) -> dict[str, Any] | None:
    """Return authoritative deferred-init failure from DB value or fallback sidecar."""

    if isinstance(candidate, dict):
        return candidate
    return _read_deferred_failure_fallback(terminal_id)


def terminal_input_refusal(
    terminal_id: str, metadata: dict[str, Any]
) -> TerminalInputBlockedError | None:
    """The refusal for typed input to this terminal, or None to accept it (#1074).

    Provisional (#1074): a ``kiro_cli`` terminal takes input only when its row
    records that its identity check passed (``identity_verified`` True). CAO
    grants that trust from the positive record; it never infers it from a
    missing failure record. So a pane still initializing, one whose init timed
    out or was interrupted by a server restart before its header was read, and
    one whose every failure record was lost all stay refused. The refusal is
    transient (``IDENTITY_PENDING``) only while this process is still
    initializing the terminal and no failure is recorded, and permanent
    (``INIT_FAILED``) otherwise. Trust moves only from False to True, so a pane
    verified before it failed (a restart during its initial delivery) accepts
    the re-send.

    A v2 row from before the column (``identity_verified`` None) is grandfathered
    unless it carries a durable failure, in the DB or the fallback sidecar.
    Provisional (#1074): main never verified a Kiro pane, so refusing these
    would break every Kiro worker running across an upgrade.

    ``metadata`` is the caller's read of the row, which can be older than the
    record: ``_record_kiro_identity_verified`` commits True and only then
    releases the in-flight mark. So before a permanent refusal the row is read
    again, and a row that now records a passed check is accepted, as any
    verified row is; otherwise a delivery racing the record would fail for good.

    Never decides on the failure's ``exception_type``, ``kind`` or
    ``untrusted_runtime``; ``kind`` only names the failure in the message.
    Other providers are not gated here. Reads the fallback sidecar and, on the
    permanent path, the row, so it is blocking I/O: async callers to_thread it.
    """
    if metadata.get("provider") != ProviderType.KIRO_CLI.value:
        return None
    verified = metadata.get("identity_verified")
    if verified is True:
        return None
    failure = get_deferred_init_failure(terminal_id, metadata.get("deferred_init_failure"))
    if failure is None:
        # Grandfathering is for v2 rows older than the column. No v3 row can
        # predate it (v3 never launched before #1167), so an unset value on a
        # v3 row is not trust.
        if verified is None and canonical_kiro_engine(metadata.get("engine")) != "v3":
            return None
        if _is_identity_check_in_flight(terminal_id):
            return TerminalInputBlockedError(
                f"Terminal {terminal_id} has not passed its Kiro identity check yet. "
                "Retry when it is ready.",
                reason=TerminalInputBlockedReason.IDENTITY_PENDING,
            )
        kind = "identity_unverified"
    else:
        kind = failure.get("kind") or "unknown"
    if _identity_verified_now(terminal_id):
        return None
    return ProviderExitedInputBlockedError(
        f"Terminal {terminal_id} failed deferred initialization ({kind}). "
        "Refusing to deliver input.",
        reason=TerminalInputBlockedReason.INIT_FAILED,
    )


def _refuse_if_agent_changed(
    terminal_id: str,
    provider: Any,
    metadata: Optional[Dict[str, Any]],
    *,
    wait: bool = True,
    hidden_ok: bool = False,
) -> None:
    """Raise ``TerminalInputBlockedError`` when the pane may run another agent now (#1135).

    Only for a row that records a passed identity check: a Kiro row from before
    that record was never checked, and stays as it is. ``AGENT_CHANGED`` when the
    header names another agent, ``IDENTITY_PENDING`` when it cannot be read. A
    pane that is back at its shell has no header either; that refusal wins,
    because waiting cannot help there. Blocks for about 2 s at most in normal use,
    and for one read without ``wait`` or with ``hidden_ok`` (a hidden header passes).
    """
    if provider is None or not metadata or metadata.get("identity_verified") is not True:
        return
    try:
        provider.check_running_agent(wait=wait, hidden_ok=hidden_ok)
    except KiroAgentIdentityError as exc:
        _refuse_if_pane_back_at_shell(terminal_id, provider, metadata)
        changed = exc.kind == "agent_changed"
        raise TerminalInputBlockedError(
            f"Terminal {terminal_id}: {exc}",
            reason=(
                TerminalInputBlockedReason.AGENT_CHANGED
                if changed
                else TerminalInputBlockedReason.IDENTITY_PENDING
            ),
        ) from exc


def _identity_verified_now(terminal_id: str) -> bool:
    """True when a fresh read of the row records a passed Kiro identity check (#1074)."""
    try:
        fresh = get_terminal_metadata(terminal_id)
    except Exception as exc:  # noqa: BLE001 - an unread row is not trust
        logger.warning(
            "Terminal %s: could not re-read its row before refusing input: %s", terminal_id, exc
        )
        return False
    return fresh is not None and fresh.get("identity_verified") is True


def _delete_deferred_failure_fallback(terminal_id: str) -> None:
    try:
        _deferred_failure_fallback_path(terminal_id).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove deferred-init fallback for %s: %s", terminal_id, exc)


def _write_deferred_init_complete_fallback(terminal_id: str) -> bool:
    """Durably record successful deferred init when the DB ownership clear is unavailable."""

    try:
        target = _deferred_init_complete_fallback_path(terminal_id)
        _write_deferred_sidecar(target, b"complete\n")
        return True
    except Exception as exc:  # noqa: BLE001 — fail-closed retention is safer than deletion
        logger.error(
            "Could not persist deferred-init success fallback for %s: %s", terminal_id, exc
        )
        return False


def _publish_deferred_init_complete_fallback(terminal_id: str) -> bool:
    """Publish successful-init fallback without racing terminal deletion."""

    with _DEFERRED_INIT_SIDECAR_LOCK:
        try:
            if get_terminal_metadata(terminal_id) is None:
                return False
        except Exception:  # noqa: BLE001 — preserve success truth through DB outage
            pass
        return _write_deferred_init_complete_fallback(terminal_id)


def _has_deferred_init_complete_fallback(terminal_id: str) -> bool:
    try:
        return _deferred_init_complete_fallback_path(terminal_id).is_file()
    except OSError:
        return False


def _delete_deferred_init_complete_fallback(terminal_id: str) -> None:
    try:
        _deferred_init_complete_fallback_path(terminal_id).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            "Could not remove deferred-init success fallback for %s: %s", terminal_id, exc
        )


def should_retain_deferred_failure_tombstone(
    terminal_id: str, metadata: dict[str, Any] | None = None
) -> bool:
    """Return whether lifecycle cleanup must retain this terminal's registry row.

    A durable failure (DB or sidecar) is always retained. Creation-time external
    ownership is retained only while deferred init is still pending. If clearing
    that DB bit failed after a successful init, the completion sidecar is the
    durable success override and we opportunistically repair the stale bit.
    """

    if metadata is None:
        metadata = get_terminal_metadata(terminal_id)
    metadata = metadata or {}
    if get_deferred_init_failure(terminal_id, metadata.get("deferred_init_failure")) is not None:
        return True
    if not metadata.get("deferred_init_external_owner"):
        return False
    if not _has_deferred_init_complete_fallback(terminal_id):
        return True
    try:
        if update_terminal_deferred_init_external_owner(terminal_id, False):
            _delete_deferred_init_complete_fallback(terminal_id)
    except Exception as exc:  # noqa: BLE001 — the sidecar remains authoritative
        logger.debug("Deferred-init success ownership repair for %s deferred: %s", terminal_id, exc)
    return False


#: Providers whose stale rows are deleted only after ``provider_manager.cleanup_provider``
#: succeeded. Only that cleanup deletes their private launch files (Grok's home, Vibe's
#: ``tmp/vibe/<terminal-id>/`` with the MCP servers' ``env``), and after a restart the row
#: is the only way back to those files.
STALE_ROW_CLEANUP_PROVIDERS = frozenset({ProviderType.GROK_CLI.value, ProviderType.VIBE.value})


def _purge_stale_session_rows_for_recreate(session_name: str) -> None:
    """Remove stale rows for a reused session name without erasing tombstones.

    ``new_session=True`` historically bulk-deleted every DB row sharing the
    session label.  External-observer deferred failures deliberately outlive the
    provider session, so a later replacement session may legitimately reuse the
    same label while those rows still carry unacknowledged failure truth.  Keep
    such rows and remove only ordinary stale records; row deletion goes through
    ``delete_terminal_row`` so any lifecycle sidecars are reclaimed too.  A row of a
    provider in ``STALE_ROW_CLEANUP_PROVIDERS`` is deleted only after its provider
    cleanup; a deferred cleanup keeps the row for a later retry.

    The FIFO reader of each ordinary row is stopped first. When it does not stop, or
    stopping it raises, the row is the only retry handle for the reader thread and its
    FIFO file, so it is kept. Provider cleanup still runs and the ephemeral claim is
    still released, as in ``dismantle_terminal_runtime``.
    """

    for terminal in list_terminals_by_session(session_name):
        terminal_id = str(terminal["id"])
        metadata = get_terminal_metadata(terminal_id)
        if should_retain_deferred_failure_tombstone(terminal_id, metadata):
            logger.info(
                "Preserving deferred-init tombstone %s while recreating session %s",
                terminal_id,
                session_name,
            )
            continue
        try:
            reader_stopped = fifo_manager.stop_reader(terminal_id) is not False
        except Exception as e:
            logger.warning(f"Failed to stop FIFO reader for {terminal_id}: {e}")
            reader_stopped = False
        provider = metadata.get("provider") if metadata else None
        if (
            provider in STALE_ROW_CLEANUP_PROVIDERS
            and provider_manager.cleanup_provider(terminal_id) is False
        ):
            logger.warning(
                "Retaining stale %s terminal %s while recreating session %s: "
                "cleanup is deferred",
                provider,
                terminal_id,
                session_name,
            )
            continue
        if not reader_stopped:
            logger.warning(
                "Retaining stale terminal %s while recreating session %s: "
                "its FIFO reader did not stop",
                terminal_id,
                session_name,
            )
            ephemeral_service.release(terminal_id, "terminal_gone")
            continue
        delete_terminal_row(terminal_id, metadata, registry=None, end_reason="stale_cleanup")


def _resolve_existing_session_incarnation_locked(session_name: str) -> str:
    """Resolve/backfill the durable incarnation of an already-live session.

    Caller must hold the per-session lifecycle lock. The durable pointer takes
    precedence over terminal state, including when every current row failed.
    For older sessions without a pointer, active rows or exact backend identity
    proof establish membership before an atomic pointer/backfill commit.

    Legacy active rows with no incarnation are backfilled atomically. If one
    active row already carries an incarnation, all legacy active siblings are
    joined to that same value. Multiple distinct active incarnation ids are a
    corrupt lifecycle state and fail closed before a new backend window is
    created.
    """

    current = get_session_incarnation(session_name)
    if current is not None:
        return current

    rows = list_terminals_by_session(session_name)
    active_rows: list[dict[str, Any]] = []
    legacy_failed_rows: list[dict[str, Any]] = []
    for row in rows:
        failure = get_deferred_init_failure(str(row["id"]), row.get("deferred_init_failure"))
        if failure is None and not row.get("deferred_init_runtime_reclaimed"):
            active_rows.append(row)
        elif (
            failure is not None
            and not row.get("deferred_init_runtime_reclaimed")
            and not row.get("session_incarnation_id")
        ):
            legacy_failed_rows.append(row)

    # A legacy failed sibling can still be present beside a healthy conductor.
    # Backfill it only after proving exact membership, never by its session label.
    if active_rows:
        for row in legacy_failed_rows:
            exact = get_backend().cleanup_terminal_exact(
                str(row["id"]), session_name, row.get("tmux_window"), close=False
            )
            if exact.outcome == TerminalCleanupOutcome.UNKNOWN:
                raise TerminalRecordCorruptError(
                    f"Could not verify legacy failed sibling in {session_name!r}"
                )
            if exact.outcome == TerminalCleanupOutcome.STILL_PRESENT:
                active_rows.append(row)

    # Sessions predating the durable pointer may have only failed terminals.
    # Failure is not evidence that their backend session was replaced. Use the
    # exact terminal identity to prove membership without closing any window.
    if not active_rows and rows:
        for row in rows:
            if row.get("deferred_init_runtime_reclaimed"):
                continue
            exact = get_backend().cleanup_terminal_exact(
                str(row["id"]), session_name, row.get("tmux_window"), close=False
            )
            if exact.outcome == TerminalCleanupOutcome.UNKNOWN:
                raise TerminalRecordCorruptError(
                    f"Could not verify session incarnation for {session_name!r}"
                )
            if exact.outcome == TerminalCleanupOutcome.STILL_PRESENT:
                active_rows.append(row)
        if not active_rows:
            raise TerminalRecordCorruptError(
                f"No terminal proves the current incarnation of session {session_name!r}"
            )

    incarnation_ids = {
        str(row["session_incarnation_id"])
        for row in active_rows
        if row.get("session_incarnation_id")
    }
    if len(incarnation_ids) > 1:
        raise TerminalRecordCorruptError(
            f"Session {session_name!r} has multiple live incarnation ids: "
            f"{sorted(incarnation_ids)!r}"
        )

    incarnation_id = next(iter(incarnation_ids)) if incarnation_ids else uuid.uuid4().hex
    legacy_ids = [str(row["id"]) for row in active_rows if not row.get("session_incarnation_id")]
    if not update_terminals_session_incarnation(
        legacy_ids, incarnation_id, session_name=session_name
    ):
        raise TerminalRecordCorruptError(
            f"Could not atomically backfill session incarnation for "
            f"{session_name!r}: {legacy_ids!r}"
        )
    return incarnation_id


def _deferred_failure_delete_worker(terminal_id: str) -> bool:
    """Whether CAO, rather than an external lifecycle owner, must tear down.

    Local callers, cross-node callbacks and elastic workers all have an explicit
    CAO-owned failure-delivery/release contract. A terminal with none of those
    is operator/external-observer owned (Bridge is the primary example): delete
    would erase the only durable failure surface and turn a known init failure
    into a generic 404/orphaned observation.
    """

    try:
        metadata = get_terminal_metadata(terminal_id) or {}
    except Exception:  # noqa: BLE001 — unknown ownership must retain evidence
        return bool(os.environ.get("CAO_ELASTIC_WORKER_ID"))
    if metadata.get("caller_id"):
        return True
    session_name = metadata.get("tmux_session")
    if session_name:
        try:
            session_env = get_session_env(str(session_name))
            if session_env.get(CALLBACK_URL_ENV) and session_env.get(CALLBACK_TERMINAL_ID_ENV):
                return True
        except Exception:  # noqa: BLE001 — fail closed toward retaining evidence
            pass
    return bool(os.environ.get("CAO_ELASTIC_WORKER_ID"))


def _deferred_failure_delete_from_creation(
    caller_id: str | None, env_vars: Optional[dict[str, str]]
) -> bool:
    """Freeze deferred-failure ownership from terminal-creation inputs."""

    return (
        bool(caller_id)
        or bool(
            env_vars and env_vars.get(CALLBACK_URL_ENV) and env_vars.get(CALLBACK_TERMINAL_ID_ENV)
        )
        or bool(os.environ.get("CAO_ELASTIC_WORKER_ID"))
    )


async def _clear_deferred_init_external_owner(terminal_id: str) -> None:
    """Clear creation-time retention once deferred init becomes a normal live terminal."""

    for attempt in range(1, _DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS + 1):
        try:
            updated = await asyncio.to_thread(
                update_terminal_deferred_init_external_owner, terminal_id, False
            )
            if updated:
                await asyncio.to_thread(_delete_deferred_init_complete_fallback, terminal_id)
                return
            # The update helper returns False only after a successful DB query
            # proves the terminal row no longer exists. Do not turn an explicit
            # concurrent DELETE into a new orphan completion sidecar.
            await asyncio.to_thread(_delete_deferred_init_complete_fallback, terminal_id)
            return
        except Exception as exc:  # noqa: BLE001 — retry a transient DB failure
            logger.warning(
                "Deferred-init ownership clear attempt %d/%d for %s failed: %s",
                attempt,
                _DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS,
                terminal_id,
                exc,
            )
        if attempt < _DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS:
            await asyncio.sleep(0.05 * attempt)
    logger.error(
        "Could not clear deferred-init external ownership for successful terminal %s; "
        "persisting successful-init sidecar fallback",
        terminal_id,
    )
    await asyncio.to_thread(_publish_deferred_init_complete_fallback, terminal_id)


class KiroIdentityNotRecordedError(RuntimeError):
    """CAO could not durably record that a Kiro runtime passed its identity check (#1074).

    The create fails: a pane CAO cannot record as verified is not trusted with
    input, so there is no fallback record for the positive marker.
    """


async def _audit_kiro_attestation(terminal_id: str, provider_instance: Any) -> None:
    """Record what a Kiro helper's /tools and /mcp list panels showed (#1167 Phase 2).

    The header's model is audited, not refused, when it differs from the
    ``--model`` CAO launched.
    """
    attestation = getattr(provider_instance, "attestation", None)
    launch = getattr(provider_instance, "_launch", None)
    if not isinstance(attestation, KiroAttestation) or not isinstance(launch, KiroLaunch):
        return
    if launch.model is not None and attestation.model != launch.model:
        logger.warning(
            "Kiro terminal %s shows model %r in its header; CAO launched --model %r",
            terminal_id,
            attestation.model,
            launch.model,
        )
    await asyncio.to_thread(
        ephemeral_service.record_kiro_event,
        terminal_id,
        "kiro_attested",
        tags=list(attestation.tags),
        mcp_tools=dict(attestation.mcp_tools),
        model=attestation.model,
        launched_model=launch.model,
        kiro_version=launch.version,
        schema=launch.schema,
    )


async def _record_kiro_identity_verified(terminal_id: str, provider_instance: Any) -> None:
    """Write ``identity_verified`` True once the provider's header check passed (#1074).

    The evidence is the provider's own ``identity_verified`` flag, which only
    its header check sets; ``initialize()`` returning is not evidence. The
    write is retried as ``_clear_deferred_init_external_owner`` retries; if the
    row is gone or the retries run out, this raises and the create fails. On
    success the terminal leaves the in-flight set.
    """
    if getattr(provider_instance, "identity_verified", False) is not True:
        raise KiroIdentityNotRecordedError(
            f"Terminal {terminal_id}: kiro-cli started, but its provider did not report "
            "a passed agent identity check, so CAO does not trust it. No task was sent."
        )
    for attempt in range(1, _DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS + 1):
        try:
            recorded = await asyncio.to_thread(mark_terminal_identity_verified, terminal_id)
        except Exception as exc:  # noqa: BLE001 — retry a transient DB failure
            logger.warning(
                "Kiro identity record attempt %d/%d for %s failed: %s",
                attempt,
                _DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS,
                terminal_id,
                exc,
            )
        else:
            if not recorded:
                # The query succeeded and the row is gone: a concurrent DELETE.
                raise KiroIdentityNotRecordedError(
                    f"Terminal {terminal_id} was deleted before its Kiro identity "
                    "check could be recorded."
                )
            _clear_identity_check_in_flight(terminal_id)
            return
        if attempt < _DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS:
            await asyncio.sleep(0.05 * attempt)
    raise KiroIdentityNotRecordedError(
        f"Terminal {terminal_id}: its Kiro agent identity check passed, but CAO could not "
        "record it, so it does not trust the pane. No task was sent."
    )


async def recover_interrupted_deferred_init_external_owners() -> bool:
    """Turn restart-stranded external deferred inits into durable failures.

    Deferred-init tasks live only in the cao-server process.  After a restart,
    any row that still carries the creation-time external-owner bit can no
    longer make progress by itself.  Preserve an already-persisted failure (or
    sidecar), repair a successful-init completion sidecar, and otherwise publish
    an explicit ``interrupted_init`` failure so external observers see ERROR
    instead of a permanently pending tombstone/404 ambiguity.
    """

    # A False return means the durable enumeration was incomplete and a
    # startup retry must run. Current-process active workers are skipped below.
    try:
        terminal_ids = await asyncio.to_thread(
            list_pending_deferred_init_external_owner_terminal_ids
        )
    except Exception as exc:  # noqa: BLE001 — startup remains resilient
        logger.warning("Could not list interrupted deferred-init terminals: %s", exc)
        return False

    complete_scan = True
    for terminal_id in terminal_ids:
        if _is_deferred_init_external_owner_active(terminal_id):
            logger.debug(
                "Skipping restart recovery for current-process deferred-init terminal %s",
                terminal_id,
            )
            continue
        try:
            metadata = await asyncio.to_thread(get_terminal_metadata, terminal_id)
        except Exception as exc:  # noqa: BLE001 — retry on next restart/cleanup pass
            complete_scan = False
            logger.warning(
                "Could not inspect deferred-init terminal %s during restart recovery: %s",
                terminal_id,
                exc,
            )
            continue
        if not metadata:
            continue
        if (
            get_deferred_init_failure(terminal_id, metadata.get("deferred_init_failure"))
            is not None
        ):
            continue
        if _has_deferred_init_complete_fallback(terminal_id):
            await _clear_deferred_init_external_owner(terminal_id)
            continue
        # A row whose initial message is still ``pending`` may have had that
        # message typed before the restart: the deferred task clears this bit
        # only after it stores ``delivered``. ``cao launch`` rows are such rows
        # (no caller, so the bit is set), and this sweep reaches them before
        # recover_interrupted_initial_deliveries does. Say what that sweep
        # says, not "Re-assign the task." (#882). The same goes for a damaged
        # record, and for one that the startup repair marked as possibly typed.
        delivery = metadata.get("initial_delivery")
        if isinstance(delivery, dict):
            may_be_typed = delivery.get("state") == "pending" or delivery.get("typed") is True
        else:
            may_be_typed = delivery is not None
        if may_be_typed:
            interrupted_message = (
                f"Worker {terminal_id} deferred initialization was interrupted by "
                "cao-server restart before its initial message was confirmed delivered. "
                "The message may already have reached the worker, so check the terminal "
                "before you re-send the task or re-launch."
            )
        else:
            interrupted_message = (
                f"Worker {terminal_id} deferred initialization was interrupted by "
                "cao-server restart before completion. Re-assign the task."
            )
        # The reclaim decision is read from the row (#1074): a Kiro row that
        # never recorded its identity check is reclaimed like a refusal.
        await _surface_deferred_init_failure(
            terminal_id,
            kind="interrupted_init",
            message=interrupted_message,
            exception_type="ServerRestart",
            registry=None,
            typed=may_be_typed,
            delete_on_failure=False,
            provider_hint=metadata.get("provider"),
            launch_uid=metadata.get("launch_uid"),
        )
    return complete_scan


async def retry_interrupted_deferred_init_external_owners(
    *,
    initial_delay: float = 1.0,
    max_delay: float = 30.0,
) -> None:
    """Retry an incomplete startup recovery scan until one full pass succeeds.

    This is intentionally not an eternal polling loop. Once the previous
    process's durable rows have been scanned successfully there is no restart
    cohort left to discover. Retrying only after an incomplete pass closes the
    transient SQLite hole without continuously reclassifying live workers.
    """

    delay = max(0.0, float(initial_delay))
    cap = max(delay, float(max_delay))
    while True:
        await asyncio.sleep(delay)
        try:
            if await recover_interrupted_deferred_init_external_owners():
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — maintenance must remain best-effort
            logger.warning("Deferred-init restart recovery retry failed: %s", exc)
        delay = min(cap, max(0.1, delay * 2 if delay else 0.1))


def _persist_initial_delivery(
    terminal_id: str,
    state: str,
    *,
    kind: str | None = None,
    message: str | None = None,
    typed: bool = False,
    only_if_pending: bool = True,
) -> bool:
    """Settle the durable ``initial_delivery`` outcome of a deferred-init terminal.

    ``delivered`` is written once ``_confirm_worker_started_or_resubmit`` has
    seen post-dispatch evidence; ``failed`` carries the same ``kind`` vocabulary
    as ``deferred_init_failure`` plus ``waiting_user_answer`` (worker parked on
    a prompt, alive, delivery not confirmed: nothing typed if the first send was
    refused, typed at least once if a re-send was) and ``interrupted`` (settled by the
    restart sweep). Conditional on the row still reading ``pending`` so a late
    failure never overwrites a confirmed delivery and a terminal created with
    no initial message is left alone. Blocking DB I/O: callers to_thread it.

    ``typed=True`` stores ``"typed": true``: the task was, or may have been,
    typed into the pane at least once before the failure -- the first
    ``dispatch_input()`` returned, or raised in or after its write
    (``_dispatch_may_have_written``), or a restart cut the delivery off, which
    leaves no record of how far it got. Restart recovery reads it to tell the
    caller not to send the task again without checking (#882). Absent means
    nothing is known to have been typed, which is how rows written before the
    marker existed read too.
    """
    payload: dict[str, Any] = {"state": state}
    if kind:
        payload["kind"] = str(kind)
    if typed:
        payload["typed"] = True
    if message:
        payload["message"] = _sanitize_deferred_failure_message(message)
    try:
        return update_terminal_initial_delivery(
            terminal_id, payload, only_if_pending=only_if_pending
        )
    except Exception as exc:  # noqa: BLE001 — the delivery itself must not fail on bookkeeping
        logger.warning("Could not persist initial_delivery=%s for %s: %s", state, terminal_id, exc)
        return False


def _repair_damaged_initial_delivery(terminal_id: str) -> None:
    """Replace a stored ``initial_delivery`` that is not an object with a usable one.

    The damaged record shows that the terminal was created with a first task and
    nothing about what became of it. While this process still delivers the task,
    the record is ``pending`` again and that delivery settles it. Otherwise it
    becomes an ``interrupted`` one that may have been typed, so a caller who was
    not told about the task yet is told to check the terminal first (#882).
    Blocking DB I/O.
    """
    delivery: dict[str, Any] = {"state": "pending"}
    if not initial_delivery_pending(terminal_id):
        delivery = {
            "state": "failed",
            "kind": "interrupted",
            "typed": True,
            "message": (
                f"The stored outcome of worker {terminal_id}'s initial message is damaged. The "
                "message may already have reached the worker, so check the terminal before you "
                "re-send the task or re-launch."
            ),
        }
    if repair_damaged_initial_delivery(terminal_id, delivery):
        logger.warning(
            "Replaced the damaged initial_delivery of %s with state %s",
            terminal_id,
            delivery["state"],
        )


async def repair_damaged_initial_deliveries() -> None:
    """Repair every damaged ``initial_delivery`` at startup, before the restart sweeps read it.

    ``GET /terminals/{id}`` cannot return a terminal with such a record, so a live
    worker looked deleted until its create was repeated. The repair is best-effort:
    a row that stays damaged is repaired by a repeated create or the next start. It
    stops at the first locked database: every further row would wait for the same
    lock until SQLite's timeout, and nothing is served meanwhile.
    """
    try:
        terminal_ids = await asyncio.to_thread(list_damaged_initial_delivery_terminal_ids)
    except Exception as exc:  # noqa: BLE001 — startup remains resilient
        logger.warning("Could not list damaged initial deliveries: %s", type(exc).__name__)
        return
    for terminal_id in terminal_ids:
        try:
            await asyncio.to_thread(_repair_damaged_initial_delivery, terminal_id)
        except Exception as exc:  # noqa: BLE001 — the other rows are still repaired
            if isinstance(exc, OperationalError) and "database is locked" in str(exc.orig):
                logger.warning(
                    "The database is locked; damaged initial deliveries from %s on are not "
                    "repaired. A repeated create or the next start repairs them.",
                    terminal_id,
                )
                return
            logger.warning(
                "Could not repair the initial delivery of %s: %s", terminal_id, type(exc).__name__
            )


async def recover_interrupted_initial_deliveries() -> bool:
    """Settle initial deliveries stranded by a cao-server restart.

    The deferred task that owned a terminal's initial message lives only in the
    process that accepted it. After a restart a row still reading
    ``initial_delivery.state == "pending"`` can never progress, and a client
    waiting on it (``cao launch`` / ``--async``) would wait until its own
    deadline for a verdict nobody will write. Mark such rows ``failed`` with kind
    ``interrupted`` and, unless a failure is already recorded, publish the same
    ``interrupted_init`` deferred-init failure the external-owner sweep uses, so
    ``GET /terminals/{id}`` reads ERROR with the reason. Rows whose delivery is
    pending in THIS process (the in-memory mark is set) are skipped; the sweep
    runs at startup, before any new terminal can exist, so that is a safety net
    rather than a race the sweep relies on.

    Returns False when the enumeration itself failed, so the caller can retry.
    """
    try:
        terminal_ids = await asyncio.to_thread(list_pending_initial_delivery_terminal_ids)
    except Exception as exc:  # noqa: BLE001 — startup remains resilient
        logger.warning("Could not list interrupted initial deliveries: %s", exc)
        return False

    complete = True
    for terminal_id in terminal_ids:
        if initial_delivery_pending(terminal_id):
            continue
        message = (
            f"Worker {terminal_id}'s initial message was accepted but cao-server restarted "
            "before its delivery was confirmed. The message may already have reached the worker, "
            "so check the terminal before you re-send the task or re-launch."
        )
        try:
            settled = await asyncio.to_thread(
                _persist_initial_delivery,
                terminal_id,
                "failed",
                kind="interrupted",
                message=message,
                # The row stays ``pending`` from the create until the worker is
                # seen to start, so it does not show whether the task was typed
                # before the restart. Count it as possibly typed (#882).
                typed=True,
            )
            if not settled:
                continue
            # The task will never be delivered, so its assign edges would never
            # be armed: never swept, and holding the caller's own forward back
            # as nested work for good. Each is closed with a notice queued for
            # its caller, which the inbox reconciliation sweep delivers.
            try:
                from cli_agent_orchestrator.services import delegation_callback_service

                await asyncio.to_thread(
                    delegation_callback_service.handle_task_never_delivered, terminal_id
                )
            except Exception as exc:  # noqa: BLE001 - best-effort, like the notice paths
                logger.warning(
                    "Could not close delegation edges of interrupted %s: %s", terminal_id, exc
                )
            metadata = await asyncio.to_thread(get_terminal_metadata, terminal_id)
            if not metadata:
                continue
            if (
                get_deferred_init_failure(terminal_id, metadata.get("deferred_init_failure"))
                is None
            ):
                # The same decision _surface_deferred_init_failure makes, from
                # this row (#1074). This sweep still neither notifies nor deletes.
                untrusted = _runtime_untrusted_from_row(metadata)
                persisted = await asyncio.to_thread(
                    _persist_deferred_init_failure,
                    terminal_id,
                    kind="interrupted_init",
                    message=message,
                    exception_type="ServerRestart",
                    untrusted_runtime=untrusted,
                )
                if persisted is not None and untrusted:
                    # After the failure is on the row, so the window is closed by
                    # exact terminal identity, never by its reusable name.
                    await asyncio.to_thread(_reclaim_deferred_failure_runtime, terminal_id)
        except Exception as exc:  # noqa: BLE001 — retry on the next pass
            complete = False
            logger.warning(
                "Could not settle interrupted initial delivery for %s: %s", terminal_id, exc
            )
    return complete


def attach_output_pipeline(
    terminal_id: str,
    session_name: str,
    window_name: str,
    *,
    replace_existing: bool = False,
) -> None:
    """Attach the FIFO reader, liveness watchdog, and pipe-pane for a terminal.

    Reader creation runs BEFORE ``pipe-pane`` starts so it captures from the
    start, and enrolls the terminal in the pipe-pane liveness watchdog (#388).
    When ``replace_existing=True`` (re-attaching a surviving pane after a
    ``cao-server`` restart), any existing pipe on the pane is stopped first so
    ``tmux pipe-pane -o`` does not toggle a stale pipe off instead of
    restarting it.
    """
    fifo_path = FIFO_DIR / f"{terminal_id}.fifo"

    def _probe_pane(s: str = session_name, w: str = window_name) -> str:
        return get_backend().get_history(s, w, tail_lines=PIPE_LIVENESS_TAIL_LINES)

    def _rearm_pipe(s: str = session_name, w: str = window_name, p: str = str(fifo_path)) -> None:
        get_backend().stop_pipe_pane(s, w)
        get_backend().pipe_pane(s, w, p)

    def _fifo_buffer_tail(t: str = terminal_id) -> str:
        return status_monitor.get_buffer(t)

    def _fifo_screen_display(t: str = terminal_id) -> Optional[str]:
        return status_monitor.get_screen_display(t)

    created = fifo_manager.create_reader(
        terminal_id,
        pane_probe=_probe_pane,
        rearm=_rearm_pipe,
        fifo_buffer_probe=_fifo_buffer_tail,
        fifo_screen_probe=_fifo_screen_display,
        cold_start_check=not replace_existing,
    )
    if created is False:
        return
    try:
        if replace_existing:
            get_backend().stop_pipe_pane(session_name, window_name)
        get_backend().pipe_pane(session_name, window_name, str(fifo_path))
    except Exception:
        try:
            fifo_manager.stop_reader(terminal_id)
        except Exception:  # noqa: BLE001 — preserve original attach failure
            pass
        raise


class TerminalReattachError(Exception):
    """An on-demand re-attach (#663) was refused; the message says why."""


def _reattach_skip_reason(terminal_id: str, row: Dict[str, Any]) -> Optional[str]:
    """Why a terminal row must not get its output pipeline re-attached, or None.

    Shared by the startup pass and the on-demand re-attach so both apply the
    same policy (#1438): deferred-init failures and their recovery, kept
    children (#1225) and ephemeral residue (#1079) stay as they are.
    """
    if (
        row.get("deferred_init_external_owner")
        or row.get("deferred_init_runtime_reclaimed")
        or get_deferred_init_failure(terminal_id, row.get("deferred_init_failure")) is not None
    ):
        return "it has a deferred-init failure or is owned by deferred-init recovery"
    if row.get("kept_until") is not None:
        return "it is a kept child retained for inspection"
    if row.get("ephemeral") and not ephemeral_service.is_live_ephemeral_terminal(terminal_id):
        return "it is ephemeral residue"
    return None


def _prime_status_from_pane(terminal_id: str, session_name: str, window_name: str) -> bool:
    """Replay the live viewport into the output pipeline once (#663).

    A re-attached pipe only carries output produced after it starts, and an
    agent that is already idle produces none: its status would stay UNKNOWN
    and its inbox (delivered only on IDLE/COMPLETED) would never drain. This
    publishes the pane's current screen the same way the #388 watchdog replays
    a re-armed pipe, so the StatusMonitor detects from what the pane shows.
    Lines are joined with CRLF for the same pyte reason given there. A read
    failure or an empty viewport publishes nothing.

    Returns True when a snapshot was published.
    """
    try:
        viewport = get_backend().get_history(session_name, window_name, visible_only=True)
    except Exception as exc:  # noqa: BLE001 — priming is best-effort
        logger.debug("Could not read viewport to prime %s: %s", terminal_id, exc)
        return False
    if not isinstance(viewport, str) or not viewport.strip():
        return False

    from cli_agent_orchestrator.services.event_bus import bus

    # ``replay`` tells the StatusMonitor this is the current screen, not output
    # of the last input, so a pending input is not credited with it.
    bus.publish(
        f"terminal.{terminal_id}.output",
        {"data": viewport.replace("\n", "\r\n"), "replay": True},
    )
    return True


def reattach_terminal(terminal_id: str, *, adopt: bool = False) -> Dict[str, Any]:
    """Re-attach one live terminal's output pipeline on demand (#663).

    The startup pass (``reattach_surviving_terminals``) only runs when the
    server starts. An operator who recreated a terminal's tmux window while the
    server keeps running (or whose window predates the identity stamp) needs
    the same thing for one terminal: a fresh FIFO reader enrolled in the
    liveness watchdog, ``pipe-pane`` stopped and restarted, and the status
    primed from the live viewport so pending inbox messages can be delivered.

    Identity is proven with ``cleanup_terminal_exact(close=False)``. A window
    that sits at the row's session/window but carries no terminal id (an
    operator-recreated window) is refused unless ``adopt=True``, which stamps
    this terminal's id on it first; the backend refuses to adopt a window that
    carries another id, or when another object already carries this one.

    Raises:
        ValueError: No terminal row has this id.
        TerminalRecordCorruptError: The row exists but cannot be read.
        TerminalReattachError: The backend has no pipe-pane, the row is not
            eligible, or the window cannot be proven to be this terminal's.
    """
    backend = get_backend()
    if backend.supports_event_inbox():
        raise TerminalReattachError(
            "this backend delivers output through its own events; there is no pipe to re-attach"
        )

    # This terminal's row only: another terminal's damaged row must not fail it.
    row = get_terminal_metadata(terminal_id)
    if row is None:
        raise ValueError(f"Terminal '{terminal_id}' not found")
    kept = get_kept_terminal(terminal_id)
    row["kept_until"] = kept["kept_until"] if kept is not None else None
    session_name = str(row.get("tmux_session") or "")
    window_name = str(row.get("tmux_window") or "")
    if not session_name or not window_name:
        raise TerminalReattachError(f"terminal {terminal_id} has no tmux session/window recorded")
    reason = _reattach_skip_reason(terminal_id, row)
    if reason is not None:
        raise TerminalReattachError(f"refusing to re-attach {terminal_id}: {reason}")

    adopted = False
    with session_lifecycle_lock(session_name):
        exact = backend.cleanup_terminal_exact(terminal_id, session_name, window_name, close=False)
        if exact.outcome == TerminalCleanupOutcome.ABSENT:
            raise TerminalReattachError(
                f"terminal {terminal_id} has no live window: {exact.detail}"
            )
        if exact.outcome != TerminalCleanupOutcome.STILL_PRESENT:
            if not adopt:
                raise TerminalReattachError(
                    f"cannot prove window {session_name}:{window_name} belongs to "
                    f"{terminal_id} ({exact.detail}); pass adopt=true to stamp it"
                )
            try:
                backend.adopt_terminal_window(terminal_id, session_name, window_name)
            except (ValueError, RuntimeError) as exc:
                # RuntimeError covers NotImplementedError (a backend without
                # adoption) and TmuxLookupError (a listing that could not be
                # read): both are refusals, not an unknown terminal or a 500.
                raise TerminalReattachError(f"cannot adopt window for {terminal_id}: {exc}")
            exact = backend.cleanup_terminal_exact(
                terminal_id, session_name, window_name, close=False
            )
            if exact.outcome != TerminalCleanupOutcome.STILL_PRESENT:
                raise TerminalReattachError(
                    f"adopted window for {terminal_id} still fails the identity check: "
                    f"{exact.detail}"
                )
            adopted = True

        # The identity scan accepts the id on a window of any name, but the
        # attach below addresses the pane by the row's window name. Prove that
        # name still resolves BEFORE tearing anything down, so a renamed window
        # is refused with the terminal's reader and status left intact.
        try:
            backend.get_history(session_name, window_name, visible_only=True)
        except (ValueError, RuntimeError) as exc:
            raise TerminalReattachError(
                f"window {session_name}:{window_name} of {terminal_id} cannot be "
                f"addressed by name: {exc}"
            )

        # Replace whatever this process holds for the terminal: a reader left
        # from the window the operator replaced would make the attach below a
        # no-op, and its status buffer describes a screen that no longer exists.
        if fifo_manager.stop_reader(terminal_id) is False:
            raise TerminalReattachError(
                f"the previous FIFO reader for {terminal_id} did not stop; retry"
            )
        status_monitor.reset_buffer(terminal_id, keep_turn_tracking=True)
        try:
            attach_output_pipeline(terminal_id, session_name, window_name, replace_existing=True)
        except (ValueError, RuntimeError) as exc:
            # The window vanished (or tmux could not be read) between the
            # checks above and the attach: a conflict, not an unknown terminal.
            # The reader is already stopped here: the caller has to retry.
            raise TerminalReattachError(
                f"re-attach of {terminal_id} failed after its reader was stopped; " f"retry: {exc}"
            )

    status_monitor.seed_from_viewport(terminal_id, session_name, window_name)
    # The replay is flagged as such: an input still pending (including one that
    # went to the dead window) is not credited with the current screen.
    primed = _prime_status_from_pane(terminal_id, session_name, window_name)
    logger.info(
        "Re-attached output pipeline for terminal %s (%s:%s, adopted=%s, primed=%s)",
        terminal_id,
        session_name,
        window_name,
        adopted,
        primed,
    )
    return {
        "terminal_id": terminal_id,
        "session_name": session_name,
        "window_name": window_name,
        "adopted": adopted,
        "primed": primed,
    }


def reattach_surviving_terminals() -> int:
    """Re-attach FIFO readers and pipe-pane for terminals that outlived a server restart (#1438).

    Runs at startup after the deferred-init, initial-delivery, and ephemeral
    sweeps so stranded tombstones and ephemeral residue are not re-attached.
    Event-inbox backends are skipped. Kept children (#1225), ERROR/deferred-init
    rows, ephemeral residue, and terminals whose session/pane is no longer live
    are skipped. A per-terminal failure is logged and leaves that terminal alone.

    For each re-attached terminal, seeds ``WAITING_USER_ANSWER`` from the live
    viewport when a blocking dialog is already open (it produces no new output
    until answered), then replays the viewport once through the output
    pipeline (#663) so an agent that sits idle still reaches IDLE/COMPLETED and
    its pending inbox messages are delivered.
    """
    try:
        backend = get_backend()
        if backend.supports_event_inbox():
            return 0
    except Exception as exc:  # noqa: BLE001 — startup remains resilient
        logger.warning("Skipping surviving terminal re-attach; backend unavailable: %s", exc)
        return 0

    try:
        rows = list_all_terminals()
    except Exception as exc:  # noqa: BLE001 — startup remains resilient
        logger.warning("Could not list terminals for surviving re-attach: %s", exc)
        return 0

    reattached = 0
    for row in rows:
        terminal_id = row.get("id")
        session_name = row.get("tmux_session")
        window_name = row.get("tmux_window")
        if not terminal_id or not session_name or not window_name:
            continue
        tid = str(terminal_id)
        sess = str(session_name)
        win = str(window_name)
        try:
            if _reattach_skip_reason(tid, row) is not None:
                continue

            exact = backend.cleanup_terminal_exact(tid, sess, win, close=False)
            if getattr(exact, "outcome", None) != TerminalCleanupOutcome.STILL_PRESENT:
                continue

            attach_output_pipeline(tid, sess, win, replace_existing=True)
            reattached += 1
            status_monitor.seed_from_viewport(tid, sess, win)
            _prime_status_from_pane(tid, sess, win)
        except Exception as exc:  # noqa: BLE001 — one terminal must not stop the rest
            logger.warning(
                "Failed to re-attach surviving terminal %s (%s:%s): %s",
                tid,
                sess,
                win,
                exc,
            )
    if reattached:
        logger.info("Re-attached output pipeline for %d surviving terminal(s)", reattached)
    return reattached


def _persist_deferred_init_failure(
    terminal_id: str,
    *,
    kind: str,
    message: str,
    untrusted_runtime: bool,
    exception_type: str | None = None,
    rule: str | None = None,
) -> dict[str, Any] | None:
    """Persist one server-owned deferred-init failure outside consumer metadata.

    ``untrusted_runtime`` records the reclaim decision (#1074) for clients; the
    input gate reads the terminal's ``identity_verified``, never this field.
    ``rule`` is a Kiro refusal's machine string when the failure was one.
    """

    failure: dict[str, Any] = {
        "phase": "deferred_init",
        "kind": str(kind),
        "message": _sanitize_deferred_failure_message(message),
        "untrusted_runtime": bool(untrusted_runtime),
    }
    if exception_type:
        failure["exception_type"] = str(exception_type)
    if rule:
        failure["rule"] = str(rule)
    if not update_terminal_deferred_init_failure(terminal_id, failure):
        return None
    _delete_deferred_failure_fallback(terminal_id)
    return failure


def _kiro_refusal_rule(exc: BaseException) -> str | None:
    """The machine string of a Kiro refusal, for the persisted failure (provisional, #1167).

    Phase 1's and the helper's refusals carry ``code``; the identity check's
    carries ``kind``.
    """
    if isinstance(exc, KiroV3Refusal):
        return exc.code
    if isinstance(exc, KiroAgentIdentityError):
        return exc.kind
    return None


def _runtime_untrusted_from_row(metadata: dict[str, Any]) -> bool:
    """The reclaim decision for a failure on this row (#1074).

    True for a ``kiro_cli`` runtime whose row records that its identity check
    has not passed (``identity_verified`` False): CAO wrote that row, and did
    not verify which agent the pane is running. A row from before the column
    (``identity_verified`` None) keeps its window, as live legacy rows are
    grandfathered; once it carries a failure, input to it is still refused.
    A v3 row is never grandfathered: none can predate the column (#1167).
    Provisional (#1074).
    """
    verified = metadata.get("identity_verified")
    return metadata.get("provider") == ProviderType.KIRO_CLI.value and (
        verified is False
        or (verified is None and canonical_kiro_engine(metadata.get("engine")) == "v3")
    )


def _deferred_failure_runtime_untrusted(terminal_id: str, provider_hint: str | None) -> bool:
    """Decide once, before a failure is persisted, whether its runtime is untrusted.

    From the row (``_runtime_untrusted_from_row``). When the row cannot be read,
    the caller's provider hint stands in and the identity counts as not
    verified. Blocking DB I/O: callers to_thread it.
    """
    try:
        metadata = get_terminal_metadata(terminal_id)
    except Exception as exc:  # noqa: BLE001 — a DB outage must not trust the runtime
        logger.warning(
            "Deferred-init failure %s: could not read its row for the reclaim decision: %s",
            terminal_id,
            exc,
        )
        metadata = None
    if metadata:
        return _runtime_untrusted_from_row(metadata)
    return provider_hint == ProviderType.KIRO_CLI.value


def _reclaim_deferred_failure_runtime(terminal_id: str) -> bool:
    """Close a failed deferred-init terminal's window and runtime; keep its row.

    The tombstone reclaim the herdr reconciler runs for a pane that already
    ended, with the window close included. The row carries its failure or the
    creation-time external-owner bit, so ``dismantle_terminal_runtime`` closes
    the window by exact terminal identity, never by its reusable name. On
    success the row is marked ``deferred_init_runtime_reclaimed`` and stays as
    the durable failure surface. Blocking tmux/DB I/O: callers to_thread it.

    Returns False when the runtime could not be proven gone; the row is then
    left unmarked, so a later delete retries the close, and ``dispatch_input``
    refuses input to it meanwhile.
    """
    try:
        # As the CAO-owned path does (_notify_caller_of_deferred_failure), release
        # any ephemeral binding with the failure's reason first: the first
        # release wins. Then snapshot the scrollback while the pane exists, and
        # dismantle.
        ephemeral_service.release(terminal_id, "launch_failed")
        metadata = capture_terminal_snapshot(terminal_id)
        if not metadata:
            # The row is gone: a concurrent DELETE owns the teardown now.
            return False
        if not dismantle_terminal_runtime(terminal_id, metadata, kill_window=True):
            logger.warning(
                "Deferred-init failure %s: runtime reclaim deferred; its row is retained "
                "and input to it is refused",
                terminal_id,
            )
            return False
        if not update_terminal_deferred_init_runtime_reclaimed(terminal_id, True):
            return False
    except Exception as exc:  # noqa: BLE001 — the failure record must survive a failed reclaim
        logger.warning(
            "Deferred-init failure %s: runtime reclaim failed; its row is retained and "
            "input to it is refused: %s",
            terminal_id,
            exc,
        )
        return False
    logger.info("Deferred-init failure %s: window closed, failure record retained", terminal_id)
    return True


async def _surface_deferred_init_failure(
    terminal_id: str,
    *,
    kind: str,
    message: str,
    registry: PluginRegistry | None,
    exception_type: str | None = None,
    delete_on_failure: bool | None = None,
    provider_hint: str | None = None,
    rule: str | None = None,
    typed: bool = False,
    launch_uid: str | None = None,
) -> bool:
    """Persist/notify one init failure and apply lifecycle ownership.

    ``launch_uid`` names the launch that failed. A restart (kind ``interrupted_init``)
    is no evidence about the agent itself: it may be up, so its launch is ended only
    when CAO closed its window here.

    ``typed`` is passed to ``_persist_initial_delivery``: True when the task was,
    or may have been, typed into the pane at least once before this failure.

    Returns True when CAO owns teardown, False when an external observer owns
    the retained terminal. Failure metadata is written before either branch so
    GET /terminals can remain an authoritative error surface across restarts.

    A Kiro runtime whose identity CAO did not durably verify must not outlive
    its failure even when an external observer owns the row (#1074): it may be
    kiro-cli's kiro_default fallback, with every built-in tool and its
    trust-all-tools consent accepted. That decision is made once, here, from the
    row (``provider_hint`` stands in when the row cannot be read), and recorded
    in the failure as ``untrusted_runtime``. Such a runtime has its window
    closed and its runtime dismantled, and only the failure row is retained.
    CAO-owned teardown already closes the window. Provisional (#1074): a Kiro
    pane verified before it failed, and every other provider's failure, keep
    their runtime for the owner, as before.
    """
    from cli_agent_orchestrator.services.memory_briefing import discard_briefing_block

    discard_briefing_block(terminal_id)

    delete_worker = (
        bool(delete_on_failure)
        if delete_on_failure is not None
        else await asyncio.to_thread(_deferred_failure_delete_worker, terminal_id)
    )
    untrusted = await asyncio.to_thread(
        _deferred_failure_runtime_untrusted, terminal_id, provider_hint
    )
    persisted = False
    terminal_missing = False
    failure_payload: dict[str, Any] = {
        "phase": "deferred_init",
        "kind": str(kind),
        "message": _sanitize_deferred_failure_message(message),
        "untrusted_runtime": untrusted,
    }
    if exception_type:
        failure_payload["exception_type"] = str(exception_type)
    if rule:
        failure_payload["rule"] = str(rule)
    for attempt in range(1, _DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS + 1):
        try:
            failure = await asyncio.to_thread(
                _persist_deferred_init_failure,
                terminal_id,
                kind=kind,
                message=message,
                exception_type=exception_type,
                rule=rule,
                untrusted_runtime=untrusted,
            )
            persisted = failure is not None
            if persisted:
                break
            # None means the DB query succeeded but the row is gone. A
            # concurrent explicit DELETE owns the terminal now; publishing a
            # failure sidecar afterwards would create an unreferenced tombstone.
            terminal_missing = True
            break
        except Exception as exc:  # noqa: BLE001 — lifecycle action must still run
            logger.warning(
                "Deferred-init failure persistence attempt %d/%d for %s failed: %s",
                attempt,
                _DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS,
                terminal_id,
                exc,
            )
        if attempt < _DEFERRED_INIT_FAILURE_PERSIST_ATTEMPTS:
            await asyncio.sleep(0.05 * attempt)
    if not persisted:
        logger.error(
            "Deferred-init failure for %s could not be persisted in SQLite",
            terminal_id,
        )
        # CAO-owned failures are immediately notified/teardown and do not need a
        # long-lived tombstone. External owners do: if SQLite is temporarily
        # unavailable, persist a small sidecar so GET /terminals remains able to
        # surface ERROR after the DB recovers or the server restarts.
        if not delete_worker and not terminal_missing:
            await asyncio.to_thread(
                _publish_deferred_failure_fallback, terminal_id, failure_payload
            )
    # Close an untrusted runtime first, now that the row carries the failure (or
    # the creation-time external-owner bit) and so is closed by exact terminal
    # identity, never by its reusable name.
    reclaimed: bool | None = None
    if untrusted and not delete_worker and not terminal_missing:
        reclaimed = await asyncio.to_thread(_reclaim_deferred_failure_runtime, terminal_id)
    # Delivery of the initial message (if this terminal had one) is now not
    # confirmed. It is known not to have been typed only for some kinds (such
    # as provider_exited); task_not_started and provider_exited_after_dispatch,
    # among others, may already have typed it (utils/terminal.py). Settle its
    # durable outcome alongside the failure marker so a client waiting on
    # initial_delivery stops with the reason (#566).
    if not terminal_missing:
        await asyncio.to_thread(
            _persist_initial_delivery,
            terminal_id,
            "failed",
            kind=kind,
            message=message,
            typed=typed,
        )
    if not terminal_missing and (kind != "interrupted_init" or reclaimed):
        # Issue #1082: the launch ended here, whoever owns the row's teardown.
        # A retained external-owner tombstone (or a deferred Grok cleanup)
        # would otherwise keep the record open until some later delete stamped
        # an unrelated reason. First reason wins, so the CAO-owned teardown
        # below cannot overwrite it.
        await asyncio.to_thread(
            _finalize_launch_best_effort,
            terminal_id,
            end_reason="launch_failed",
            launch_uid=launch_uid,
        )
    notification = _sanitize_deferred_failure_message(message)
    if delete_worker:
        notification += " The failed worker terminal will be torn down."
    elif reclaimed:
        notification += (
            " CAO had not verified its Kiro agent identity when initialization ended, so "
            "its window was closed; the failure record is retained for its external "
            "lifecycle owner."
        )
    elif reclaimed is False:
        notification += (
            " CAO had not verified its Kiro agent identity when initialization ended, and "
            "closing its window could not be confirmed; input to it is refused. The "
            "failure record is retained for its external lifecycle owner; deleting the "
            "terminal closes the window."
        )
    else:
        notification += " The failed worker terminal is retained for its external lifecycle owner."
    await asyncio.to_thread(
        _notify_caller_of_deferred_failure,
        terminal_id,
        notification,
        registry,
        delete_worker,
    )
    return delete_worker


# --- deferred-init submit verification ----------------------------------------
# send_input delivers via paste-buffer → fixed sleep → Enter (clients/tmux.py).
# That fixed sleep only guesses when the TUI is input-ready; when it guesses
# wrong the Enter (or the whole paste) is dropped and the message sits
# unsubmitted in the prompt box. In the deferred-init path nobody blocks on
# completion, so a dropped submit leaves the worker IDLE forever with the task
# never started and NO exception raised — the supervisor then waits on a
# callback that can never arrive. Confirm the worker actually began processing
# and re-submit if it did not.
_DEFERRED_SUBMIT_CONFIRM_TIMEOUT = (
    TURN_START_CONFIRM_SECONDS  # per-attempt wait for the PROCESSING edge
)
_DEFERRED_SUBMIT_MAX_RESUBMITS = 3
# Statuses proving the worker accepted the task (left the ready IDLE state).
# WAITING_USER_ANSWER counts: the worker consumed the input and is now asking.
_DEFERRED_STARTED_STATUSES = {
    TerminalStatus.PROCESSING,
    TerminalStatus.COMPLETED,
    TerminalStatus.WAITING_USER_ANSWER,
}


class _ProviderTaskRefused(RuntimeError):
    """The pane shows a provider error for the task CAO already sent."""


def _worker_is_started_direct(
    terminal_id: str, provider, *, accept_retained_completed: bool = True
) -> bool:
    """Direct visible-screen status check bypassing the event-driven status cache.

    The deferred-init retry loop polls ``status_monitor.get_status()`` which
    returns the **cached** status updated only by the event-driven pipeline
    (pyte screener at rising-edge/quiescence edges). When that lags behind
    reality the cached status stays IDLE even though the worker already
    transitioned to PROCESSING.

    ``accept_retained_completed=False`` is for callers whose receiver may still
    show an EARLIER turn's completion marker (the inbox path: every receiver
    has history). A probe that cannot tell which turn completed then counts
    only live verdicts -- PROCESSING and WAITING_USER_ANSWER -- as started; a
    provider whose detector binds COMPLETED to the dispatched turn
    (``direct_status_probe_has_turn_identity``) keeps COMPLETED as evidence.
    The deferred-init caller keeps the default: a fresh worker has no earlier
    turn on screen, so its COMPLETED can only be this turn's.

    Kimi requires evidence from the rolling byte buffer cleared by send_input
    before dispatch. Capture-pane history can retain a previous completed turn,
    so it is never supplied to Kimi's execution-evidence latch. Other opted-in
    providers use their existing live capture-pane status contract.

    Only providers that set ``supports_direct_status_probe = True`` should
    be passed to this function; the ``get_status()`` contract for other
    providers (e.g. kiro_cli, antigravity_cli, cursor_cli) relies on
    dispatch bookkeeping and cannot distinguish IDLE from COMPLETED on a
    rendered capture-pane snapshot. Kimi opts in with a separate evidence hook.
    """
    try:
        metadata = get_terminal_metadata(terminal_id)
        if not metadata:
            return False
        session_name = metadata.get("tmux_session")
        window_name = metadata.get("tmux_window")
        if not session_name or not window_name:
            return False
        if getattr(provider, "requires_execution_evidence", False) is True:
            # The evidence parser mutates a provider-side acceptance latch.  It
            # must therefore run atomically with the StatusMonitor buffer epoch
            # reset performed by send_input; sampling with get_buffer() and
            # mutating later lets an old in-flight probe certify a newer turn.
            if status_monitor.probe_execution_evidence(terminal_id, provider):
                return True
            # Kimi deliberately refuses cached PROCESSING/COMPLETED as pickup
            # evidence because those statuses can be retained from an older
            # turn. ERROR is different: after this dispatch it is a terminal
            # provider verdict, not evidence of successful work, and the only
            # safe recovery is to stop re-delivery and let the caller observe
            # the error. This also covers providers that adopt the same strict
            # execution-evidence contract later.
            return status_monitor.get_status(terminal_id) == TerminalStatus.ERROR
        output = get_backend().get_history(session_name, window_name, tail_lines=200)
        status = provider.get_status(output)
        if status == TerminalStatus.WAITING_USER_ANSWER:
            note_dialog_sighting(terminal_id)  # not read through StatusMonitor.get_status
    except Exception:
        logger.debug(
            "Direct status probe for %s failed (falling through to cached path)",
            terminal_id,
            exc_info=True,
        )
        return False
    if (
        status == TerminalStatus.COMPLETED
        and not accept_retained_completed
        and getattr(provider, "direct_status_probe_has_turn_identity", False) is not True
    ):
        # The marker on screen may belong to the previous turn; this probe
        # cannot tell, so it is not evidence that THIS delivery was accepted.
        return False
    return status in _DEFERRED_STARTED_STATUSES


def _capture_current_composer_region(
    terminal_id: str, *, input_pane: bool = False
) -> Optional[str]:
    """The text in the CLI's input box, or None if it cannot be read.

    With ``input_pane``, another pane that would get the next paste counts as a box with text.
    """
    try:
        metadata = get_terminal_metadata(terminal_id)
        if not metadata:
            return None
        provider = provider_manager.get_provider(terminal_id)
        if provider is None:
            return None
        backend = get_backend()
        viewport = backend.get_history(
            metadata["tmux_session"],
            metadata["tmux_window"],
            strip_escapes=True,
            visible_only=True,
            input_pane=input_pane,
        )
        if input_pane and not viewport:
            return "(another pane)"
        if _current_pane_hold(terminal_id) is not None:
            # A provider can find a dialog while it looks for its input box, and then
            # reports only that there is no box.
            _screen_shows_dialog(terminal_id, provider, viewport)
        return provider.extract_current_composer(viewport)
    except Exception:
        logger.debug("Failed to capture current composer for %s", terminal_id, exc_info=True)
        return None


def input_box_is_empty(terminal_id: str, *, input_pane: bool = False) -> Optional[bool]:
    """True only when the CLI's input box is on screen and holds nothing; None if CAO can't read it.

    With ``input_pane``, False also when the next paste reaches another pane.
    """
    box = _capture_current_composer_region(terminal_id, input_pane=input_pane)
    return None if box is None else box == ""


def _normalized_box_text(text: str) -> str:
    return "".join(character.casefold() for character in text if character.isalnum())


def _message_in_composer(
    terminal_id: str,
    message: str,
    seen: Optional[list[Optional[str]]] = None,
    *,
    require_whole_draft: bool = False,
) -> Optional[bool]:
    """Whether the current editable composer contains the message text, if knowable.

    Three answers, and the difference between the last two is load-bearing:

    - ``True``: the provider extracted its live composer and the bounded
      trailing probe of the message is in it. Only the Enter was swallowed; a
      bare Enter submits exactly what is there.
    - ``False``: the composer was extracted and the message is NOT in it. The
      paste itself was dropped, so a full re-send cannot double anything.
    - ``None``: the composer cannot be read, the match depends on an ambiguous
      tail, or the message is too short to probe for. Nothing is known about
      what a full re-send would land
      on top of. A caller that must not duplicate (the inbox path) sends nothing
      in this case; the deferred-init path still re-sends when the box it
      read is empty or unreadable, never when it holds anything (see
      ``redeliver_dropped_message_with_boundary``).

    With ``require_whole_draft``, only a matching draft allows recovery.
    Even a known empty box is inconclusive: a fast reply can clear it before
    any execution evidence reaches the monitor.

    The pane can retain historical deliveries, so cursor-adjacent or transcript
    text is never an input boundary; only the provider's own composer is.

    ``seen``, when given, receives the composer as read, so a caller can tell
    an empty box from one holding something else without reading it twice.
    """
    normalized_message = _normalized_box_text(message)
    probe = normalized_message[-_CURRENT_COMPOSER_PROBE_MAX_CHARS:]
    if len(probe) < 8:
        if seen is not None:
            seen.append(_capture_current_composer_region(terminal_id))
        return None

    composer = _capture_current_composer_region(terminal_id)
    if seen is not None:
        seen.append(composer)
    if composer is None:
        return None
    certain = getattr(composer, "certain_prefix", composer)
    if require_whole_draft:
        # False would authorize a second paste after a fast submission.
        if certain == composer and composer.split() == message.split():
            return True
        return None
    if probe in _normalized_box_text(certain):
        return True
    if certain != composer and probe in _normalized_box_text(composer):
        return None
    return False


def inbox_draft_pending(terminal_id: str) -> Optional[bool]:
    """A paste repaint alone can earn a fresh PROCESSING stamp.

    ``None`` means the box cannot be read, or holds a collapsed paste, and no
    activity followed the send.
    """
    try:
        provider = provider_manager.get_provider(terminal_id)
    except (ValueError, TerminalRecordCorruptError):
        return False
    if getattr(provider, "requires_whole_draft_for_inbox", False) is not True:
        return False
    composer = _capture_current_composer_region(terminal_id)
    if composer is None or isinstance(composer, ComposerPasteToken):
        # A collapsed paste or an unknown frame can still hold the draft, and
        # a running turn hides the box too. Only activity tells them apart.
        if getattr(provider, "supports_direct_status_probe", False) is True:
            started = _worker_is_started_direct(
                terminal_id, provider, accept_retained_completed=False
            )
        else:
            # A dispatch-dependent detector can report PROCESSING on an old
            # frame. Use only activity observed since the send.
            started = status_monitor.probe_execution_evidence(terminal_id, provider)
        return False if started else None
    # Any readable draft can cause the repaint. Only the recovery path
    # decides if it matches the message closely enough to retry Enter.
    return bool(composer)


def _message_visible_in_box(terminal_id: str, message: str) -> bool:
    """True when the current editable composer is known to contain the message.

    Bool view of :func:`_message_in_composer` for callers that only choose
    between a bare Enter and a full re-send; "unknown" takes the re-send path.
    """
    return _message_in_composer(terminal_id, message) is True


def redeliver_dropped_message(
    terminal_id: str,
    message: str,
    attempt: int,
    provider=None,
    *,
    full_resend_requires_probe: bool = False,
    registry: "PluginRegistry | None" = None,
    sender_id: Optional[str] = None,
    orchestration_type: Optional[OrchestrationType] = None,
) -> bool:
    """Re-deliver a message the TUI never accepted (blocking; to_thread it).

    Thin wrapper over :func:`redeliver_dropped_message_with_boundary` that keeps
    the ``bool`` contract the synchronous step path (#562) relies on. The
    deferred-init confirm loop calls the underlying function directly because it
    also needs the dispatch boundary the redelivery sampled.
    """
    started, _boundary = redeliver_dropped_message_with_boundary(
        terminal_id,
        message,
        attempt,
        provider,
        full_resend_requires_probe=full_resend_requires_probe,
        registry=registry,
        sender_id=sender_id,
        orchestration_type=orchestration_type,
    )
    return started


@dataclass
class _PasteWatch:
    """What one delivery's recovery has seen across its attempts.

    ``seen``: the box once held this paste or anything else, so it is never
    pasted again (an empty box later may mean it was submitted). ``logged``:
    a refused re-send is logged once per delivery.
    """

    seen: bool = False
    logged: bool = False


def redeliver_dropped_message_with_boundary(
    terminal_id: str,
    message: str,
    attempt: int,
    provider=None,
    *,
    full_resend_requires_probe: bool = False,
    full_resend_requires_composer_evidence: bool = False,
    screen_may_show_previous_turn: bool = False,
    registry: "PluginRegistry | None" = None,
    sender_id: Optional[str] = None,
    orchestration_type: Optional[OrchestrationType] = None,
    boundary_samples: "DispatchBoundarySamples | None" = None,
    typed_text: Optional[str] = None,
    enter_on_paste_token: bool = False,
    exact_paste_token: bool = False,
    watch: Optional[_PasteWatch] = None,
) -> tuple[bool, Optional[int]]:
    """Re-deliver a message the TUI never accepted and report the new dispatch boundary.

    One attempt of the confirm-and-redeliver loop shared by the deferred-init
    path (#479) and the synchronous step path (#562). First, when the provider
    opts in via ``supports_direct_status_probe``, a live capture-pane check
    catches a worker that IS already running but whose cached status lags
    behind (#496) — returns True (started) without sending anything. A caller
    that already holds the provider instance passes it; otherwise it is
    resolved from the registry, best-effort (a resolution failure means no
    probe, never a failed redelivery). Then the box check picks the
    redelivery: if the delivered text is still visible in the current composer
    only the Enter was swallowed (send a bare Enter); if it is absent the
    paste itself was dropped (re-deliver in full). See
    ``_message_visible_in_box`` for why guessing wrong must be avoided.

    ``full_resend_requires_probe`` gates the full re-send on the provider
    being probe-capable. Reason: the current-composer check cannot establish
    that a prompt which has already scrolled away was processed, and under the
    pyte screen path status detection runs only
    at rising-edge/quiescence — a whole turn can process inside one burst,
    leaving the cached status IDLE throughout while the prompt scrolls off —
    so for a provider without a direct status probe there is no way to
    distinguish "paste dropped" from "worker already ran" — and re-pasting
    the full message into a working worker silently runs the task twice.
    When the gate is on and the provider is not probe-capable, the
    bare-Enter branch (which cannot duplicate a task) is still taken
    whenever the text is visible; otherwise nothing is sent and False is
    returned, leaving the caller's own timeout to classify the outcome. The
    deferred-init path keeps the default (off) because it waits on
    ``_wait_for_post_dispatch_start`` for post-dispatch evidence before ever
    reaching here, and that pre-existing behavior is unchanged by this helper's
    extraction.

    ``full_resend_requires_composer_evidence`` closes the other duplicate (PR
    #1004 review, P2-3): a full re-send pastes INTO the composer without
    clearing it, so if the first paste is still sitting there (Enter swallowed,
    not paste dropped) the two copies join and the next Enter submits both --
    the agent gets the instruction twice in one prompt and plugins see two
    ``post_send_message`` events for one message. The probe cannot rule that
    out: it says whether the agent is working, not whether the composer is
    empty. With this gate on, the full re-send runs only when
    ``_message_in_composer`` returned ``False`` -- the provider read its own
    composer and the message is not in it. A provider that requires a
    whole-draft match never permits a full inbox re-send.

    ``screen_may_show_previous_turn`` tells the direct probe that a COMPLETED on
    screen may be the receiver's EARLIER turn; see
    ``_worker_is_started_direct``. The inbox path sets both; the deferred-init
    path keeps both off (fresh worker, pre-existing behavior unchanged).

    The full re-send goes through ``dispatch_input`` with ``redelivery=True``: it
    repeats the dispatch CAO is already waiting on, so the provider must treat
    it as another delivery attempt of the same logical turn rather than as a
    newly dispatched turn. That also means the full re-send inherits
    ``dispatch_input``'s own guards: a terminal in ERROR or (for a dialog-blocking
    provider carrying an orchestration type) in WAITING_USER_ANSWER raises
    ``TerminalInputBlockedError`` out of this function rather than being pasted
    into. The bare Enter does NOT go through ``dispatch_input``, so it checks
    ``_dialog_blocks_orchestrated_input`` itself and sends nothing when a dialog
    is open (#896) -- otherwise the one recovery that submits without pasting
    would be the one recovery that can answer a human's question. It is sent on
    status ERROR, but ``send_special_key`` raises ``ProviderExitedInputBlockedError``
    when the pane is back at its launch shell (#2166).

    Returns ``(started, boundary)``. ``started`` is True when the worker was
    found already running and nothing was sent; False when a redelivery was
    attempted (or deliberately skipped). ``boundary`` is the output generation
    sampled before the redelivery's keys reached the pane -- the fresh baseline
    the next confirmation wait must use, so that evidence has to be earned
    after THIS attempt rather than after the original dispatch (PR #566 review,
    gutosantos82: the recency bar has to advance per attempt). It is ``None``
    when nothing was sent, in which case the caller keeps its current baseline.
    A bare Enter samples the current generation directly: it submits the paste
    that is already in the composer, so there is no monitor arm or buffer clear
    to repeat, but output that follows it is still the only output that can
    prove this attempt was accepted.

    ``boundary_samples``, when given, is handed to the full re-send's
    ``dispatch_input`` and receives both of its samples. The bare Enter takes one
    sample, so it only sets ``bare_enter_sent`` there. It is left untouched when
    nothing is sent.

    ``typed_text`` is what the first dispatch typed when that was not ``message``
    (see ``dispatch_input``); the composer and a paste token are compared with it.

    A full re-send never lands on a box read as holding anything (a collapsed
    paste, ``ComposerPasteToken``, content unknown; other text; an ambiguous
    tail), nor on one a delivery's ``watch`` saw holding something before. A box
    that cannot be read keeps the paths above. ``enter_on_paste_token`` (new
    worker only) allows one bare Enter, on attempt 1, for a box holding just one
    paste token at least as large as the typed text: CAO's own paste into a box
    it started empty. With ``exact_paste_token`` (inbox messages typed together)
    it must have exactly that size: a person may have put a draft there.
    """
    in_box_text = message if typed_text is None else typed_text
    if provider is None:
        try:
            provider = provider_manager.get_provider(terminal_id)
        except Exception:
            provider = None
    probe_capable = provider is not None and getattr(
        provider, "supports_direct_status_probe", False
    )
    if probe_capable:
        if _worker_is_started_direct(
            terminal_id,
            provider,
            accept_retained_completed=not screen_may_show_previous_turn,
        ):
            return True, None
    seen: list[Optional[str]] = []
    if (
        full_resend_requires_composer_evidence
        and getattr(provider, "requires_whole_draft_for_inbox", False) is True
    ):
        in_composer = _message_in_composer(terminal_id, in_box_text, seen, require_whole_draft=True)
    else:
        in_composer = _message_in_composer(terminal_id, in_box_text, seen)
    composer = seen[0] if seen and isinstance(seen[0], str) else None
    token = composer if isinstance(composer, ComposerPasteToken) else None
    if watch is not None and (composer or "").strip():
        watch.seen = True
    submit_token = (
        token is not None
        and enter_on_paste_token
        and attempt == 1
        and token.covers(in_box_text, exactly=exact_paste_token)
    )
    if in_composer is True or submit_token:
        # The bare Enter is machine-originated input too, and it is the ONE
        # recovery that does not go through ``dispatch_input`` -- so #896's
        # dialog guard, which lives there, never sees it. An Enter into an open
        # choice widget is worse than a paste: it submits whichever option is
        # highlighted, answering a question reserved for a human, with no text
        # involved at all.
        #
        # On most recorded dialog captures the composer disappears. A dialog
        # can also overlay a composer that remains readable, so guard the
        # bare Enter even when a provider extracted the current draft.
        #
        # The pane check is here for the reason it is in ``dispatch_input``: on
        # a native-status backend that status can read ready with a dialog open.
        blocked_by_status = _dialog_blocks_orchestrated_input(
            provider, orchestration_type, status_monitor.get_status(terminal_id)
        )
        if blocked_by_status or _pane_shows_dialog_native_status_missed(
            terminal_id, provider, orchestration_type
        ):
            logger.warning(
                "Delivery to %s is unsubmitted but the terminal is waiting on a user "
                "answer%s; skipping the bare-Enter re-submit so it cannot answer the "
                "dialog (attempt %d)",
                terminal_id,
                (
                    ""
                    if blocked_by_status
                    else " (its reported status was ready; the native-status pane check "
                    "found a dialog on screen)"
                ),
                attempt,
            )
            return False, None
        logger.warning(
            "Delivery to %s unsubmitted (Enter swallowed); " "re-submitting via Enter (attempt %d)",
            terminal_id,
            attempt,
        )
        # This Enter hands over the task, so another agent refuses it (#1135). A hidden
        # header does not: the task was typed after a full check, and without this Enter
        # it could stay in the box.
        _refuse_if_agent_changed(
            terminal_id, provider, get_terminal_metadata(terminal_id), hidden_ok=True
        )
        boundary = status_monitor.output_generation(terminal_id)
        send_special_key(terminal_id, "Enter")
        if boundary_samples is not None:
            boundary_samples.bare_enter_sent = True
        return False, boundary
    if full_resend_requires_composer_evidence and in_composer is None:
        # A re-send could duplicate the first paste or submit someone else's draft.
        logger.warning(
            "Delivery to %s unconfirmed: composer cannot be read or the draft cannot be verified. "
            "Skipping full re-send (attempt %d)",
            terminal_id,
            attempt,
        )
        return False, None
    if getattr(provider, "execution_evidence_ambiguous", False) is True:
        logger.warning(
            "Delivery to %s is unconfirmed after execution context was evicted; "
            "skipping full re-send to avoid a duplicate task (attempt %d)",
            terminal_id,
            attempt,
        )
        return False, None
    if full_resend_requires_probe and not probe_capable:
        # No probe → cannot rule out a working worker whose prompt left the
        # pane; a full re-send could silently duplicate the task. Skip the
        # re-send and let the caller's own deadline classify the outcome.
        logger.warning(
            "Delivery to %s not accepted and provider is not probe-capable; "
            "skipping full re-send to avoid a duplicate task (attempt %d)",
            terminal_id,
            attempt,
        )
        return False, None
    # A box that cannot be read keeps today's re-send (a known limit: it may hold
    # the first paste). One seen holding something, now or before, gets nothing.
    held = bool((composer or "").strip())
    if held or (watch is not None and watch.seen):
        if watch is not None:
            # The re-send not tried here would have been refused on a provider
            # that is gone; keep that report: the task's effect is unknown.
            _refuse_if_provider_gone(
                terminal_id, provider, get_terminal_metadata(terminal_id) or {}
            )
        if watch is None or not watch.logged:
            logger.warning(
                "Delivery to %s not accepted and its composer %s; not pasting the "
                "message again (attempt %d)",
                terminal_id,
                (
                    "holds a collapsed paste"
                    if token is not None
                    else "holds other text" if held else "held it before"
                ),
                attempt,
            )
        if watch is not None:
            watch.logged = True
        return False, None
    logger.warning(
        "Delivery to %s not accepted (paste dropped); " "re-delivering message (attempt %d)",
        terminal_id,
        attempt,
    )
    boundary = dispatch_input(
        terminal_id,
        message,
        registry=registry,
        sender_id=sender_id,
        orchestration_type=orchestration_type,
        redelivery=True,
        boundary_samples=boundary_samples,
        typed_text=typed_text,
    )
    return False, boundary


async def _wait_for_post_dispatch_start(
    terminal_id: str,
    dispatch_generation: Optional[int],
    timeout: float,
    polling_interval: float = 0.5,
    *,
    pre_dispatch_status: Optional[TerminalStatus] = None,
) -> bool:
    """Wait for a started status that is EVIDENCE OF THIS TURN, not a cached one.

    Round-6 review (haofeif), P1. ``wait_until_status`` returns on the first poll
    whose value is in the target set, and a status VALUE cannot say when it was
    earned. Provider startup output can legitimately parse as COMPLETED, which
    then latches (``_STICKY_READY_STATUSES``), and ``send_input`` only ARMS the
    next transition without touching the cached value. So a pre-dispatch
    COMPLETED satisfied confirmation instantly -- measured at 0.008s against an
    exact head -- releasing the pending-delivery mask before the new task had
    emitted anything.

    Round-9 review (haofeif), P1. Reading the cached status and the global output
    generation as two independent values was not enough either: any post-boundary
    frame (a spinner redraw, a late MCP startup line) advances the generation
    without downgrading the sticky COMPLETED, and the pair then reads as "started
    status + new output" -- a false confirmation of a send whose Enter was
    swallowed. The requirement is causal, so it is checked on ONE observation:
    ``status_monitor.status_observation`` returns the applied status together with
    the output generation it was EARNED at (stamped when the detection was
    applied), and confirmation requires that stamp, not the current counter, to
    exceed ``dispatch_generation``. A status latched before the send keeps its
    pre-send stamp however much unrelated output lands afterwards; a status the
    worker earned by producing output for this task carries a newer one.

    ``dispatch_generation`` is ``status_monitor.output_generation()`` sampled at
    the dispatch boundary INSIDE ``dispatch_input`` -- armed, buffer cleared, no
    key sent yet. That counter and the stamp are the same one, the screen
    generation: a chunk that changes no cell (agy's idle mode block) moves neither,
    so it can never make a send that did not reach the pane look like output after
    it. Two things are deliberately NOT in it: the arm bump (so a
    redelivery's own ``notify_input_sent`` cannot satisfy the gate on a
    still-cached COMPLETED), and output emitted during ``send_keys``' submit delay
    (so a fast worker that completes before the send returns is confirmed, not
    resubmitted to and torn down).

    Event-inbox backends (herdr) start no FIFO reader, so no output generation
    ever advances for them and ``dispatch_generation`` is ``None``. That used to
    disable the recency requirement outright, which the round-9 review named as a
    bypass: ``get_native_status`` can keep reporting the PREVIOUS turn's COMPLETED
    until the new inbox event lands, and an unconditional pass accepted it. They
    are now judged by TRANSITION instead: the caller samples the on-demand status
    immediately before dispatching (``pre_dispatch_status``), and a started
    status counts only if it differs from that sample or is PROCESSING (herdr's
    ``working`` is a live state, never a retained verdict). A turn whose
    pre-dispatch reading was already COMPLETED must therefore be seen working or
    waiting before its completion is believed; a sub-poll-interval turn that goes
    straight from the old COMPLETED to a new one is the residual this cannot
    distinguish, and it fails toward resubmission rather than toward a false
    confirmation.
    """
    started, _ = await _observe_post_dispatch_start(
        terminal_id,
        dispatch_generation,
        timeout,
        polling_interval,
        pre_dispatch_status=pre_dispatch_status,
    )
    return started


async def _observe_post_dispatch_start(
    terminal_id: str,
    dispatch_generation: Optional[int],
    timeout: float,
    polling_interval: float = 0.5,
    *,
    pre_dispatch_status: Optional[TerminalStatus] = None,
    earlier_generation: Optional[int] = None,
) -> tuple[bool, bool]:
    """``_wait_for_post_dispatch_start``, also reporting evidence it had to refuse.

    Returns ``(started, refused_earlier_evidence)``. The second value is True
    when ``started`` is False and some poll saw a started status stamped above
    ``earlier_generation`` (and so not above ``dispatch_generation``). That is a
    status earned from output that landed between ``dispatch_input``'s two
    boundary samples (#709): it would have confirmed this send before the
    boundary moved to the pane write. It is always False when
    ``earlier_generation`` is ``None``.
    """
    refused_earlier_evidence = False
    deadline = time.monotonic() + timeout
    while True:
        observation = status_monitor.status_observation(terminal_id)
        status = observation.status
        if status in _DEFERRED_STARTED_STATUSES:
            if dispatch_generation is None:
                if status == TerminalStatus.PROCESSING or status != pre_dispatch_status:
                    return True, False
            elif observation.output_generation is not None:
                if observation.output_generation > dispatch_generation:
                    return True, False
                if (
                    earlier_generation is not None
                    and observation.output_generation > earlier_generation
                ):
                    refused_earlier_evidence = True
        if time.monotonic() >= deadline:
            return False, refused_earlier_evidence
        await asyncio.sleep(polling_interval)


async def _confirm_worker_started_or_resubmit(
    terminal_id: str,
    message: str,
    registry: "PluginRegistry | None",
    sender_id: Optional[str],
    orchestration_type: Optional[OrchestrationType],
    provider=None,
    dispatch_generation: Optional[int] = None,
    pre_dispatch_status: Optional[TerminalStatus] = None,
    earlier_dispatch_generation: Optional[int] = None,
    watch: Optional[_PasteWatch] = None,
) -> bool:
    """Confirm a deferred-init worker began processing; re-submit if not.

    Returns True once the terminal reaches a started status EARNED AFTER dispatch
    (see ``_wait_for_post_dispatch_start``), False if it never does after all
    resubmit attempts. Blocking tmux/DB I/O runs off the loop via to_thread so
    concurrent deferred inits aren't frozen.

    Raises ``_ProviderTaskRefused`` if the provider reports a refusal for this task.

    ``earlier_dispatch_generation`` is ``dispatch_input``'s first boundary
    sample (``DispatchBoundarySamples.before_preparation``), given when the
    backend took a later one at the pane write. It covers one case (#1498
    review, haofeif and Kiro Crew, P2-1). Old output lands between the two
    samples and stamps a started status. The worker then takes the task and
    finishes so fast that no PROCESSING frame is detected: it ends on the status
    it already had, which is not stamped again. Nothing is ever stamped above
    the later boundary, so the first wait fails although the task ran. Both
    duplicate gates are off on this path, so the recovery would type the whole
    task again, up to ``_DEFERRED_SUBMIT_MAX_RESUBMITS`` times.

    So when the first wait saw only that in-between status, the composer
    decides. If it shows the task, the Enter was swallowed and the recovery
    below submits it: that is the case #709 fixed. If it does not show the task
    (empty, or unreadable), the task is counted as started, which is what the
    earlier boundary alone concluded before #709. A collapsed paste token is
    the task still unsubmitted, so it counts as not started.

    A full re-send goes through ``dispatch_input`` again, so it takes both
    samples too and has the same in-between window: its wait gets the same
    check, with the samples of that re-send. A bare Enter takes one sample and
    a skipped redelivery takes none, so neither has a window to judge.

    A bare Enter is sent only when the composer showed the task or its paste
    token. If the wait after it sees nothing but the composer now reads empty,
    the task left the input box: the turn was too fast to show a PROCESSING
    frame, and it counts as started instead of being typed again (#1524). An unreadable composer is
    not that evidence, and neither is an empty one while the status is ERROR.
    """
    if provider is None:
        try:
            provider = provider_manager.get_provider(terminal_id)
        except Exception:
            provider = None
    paste_watch = watch if watch is not None else _PasteWatch()

    async def wait_for_start(
        boundary: Optional[int], earlier: Optional[int] = None
    ) -> tuple[bool, bool]:
        if getattr(provider, "requires_execution_evidence", False) is True:
            # Cached PROCESSING/COMPLETED may be dispatch-derived too. Poll
            # independent evidence for the full grace period before resending.
            deadline = time.monotonic() + _DEFERRED_SUBMIT_CONFIRM_TIMEOUT
            while True:
                if await asyncio.to_thread(_worker_is_started_direct, terminal_id, provider):
                    return True, False
                if time.monotonic() >= deadline:
                    return False, False
                await asyncio.sleep(0.5)
        if earlier is None:
            started = await _wait_for_post_dispatch_start(
                terminal_id,
                boundary,
                timeout=_DEFERRED_SUBMIT_CONFIRM_TIMEOUT,
                pre_dispatch_status=pre_dispatch_status,
            )
            return started, False
        return await _observe_post_dispatch_start(
            terminal_id,
            boundary,
            timeout=_DEFERRED_SUBMIT_CONFIRM_TIMEOUT,
            pre_dispatch_status=pre_dispatch_status,
            earlier_generation=earlier,
        )

    async def started_after(boundary: Optional[int], earlier: Optional[int]) -> bool:
        """One wait on ``boundary``; ``earlier`` is the same send's first sample."""
        if boundary is None or earlier is None or earlier >= boundary:
            earlier = None
        started, refused_earlier_evidence = await wait_for_start(boundary, earlier)
        if started:
            return True
        # A rendered refusal takes precedence over the composer-based fallbacks.
        if getattr(provider, "detects_task_refusal_from_screen", False) is True:
            try:
                screen = await asyncio.to_thread(
                    get_backend().get_history,
                    provider.session_name,
                    provider.window_name,
                    strip_escapes=True,
                    tail_lines=2000,
                )
                error = provider.get_error_message(screen)
            except Exception:
                logger.debug("Could not read task refusal for %s", terminal_id, exc_info=True)
            else:
                if error:
                    raise _ProviderTaskRefused(error)
        if not refused_earlier_evidence:
            return False
        seen: list[Optional[str]] = []
        in_composer = await asyncio.to_thread(_message_in_composer, terminal_id, message, seen)
        if in_composer is True or (seen and isinstance(seen[0], ComposerPasteToken)):
            # A collapsed paste is the task, unsubmitted: not started.
            paste_watch.seen = True
            return False
        logger.info(
            "First task to %s: the only started status was earned from output that "
            "landed while the send was being prepared, and the composer does not show "
            "the task (%s); counting it as started rather than typing it again",
            terminal_id,
            "empty" if in_composer is False else "unreadable",
        )
        return True

    if await started_after(dispatch_generation, earlier_dispatch_generation):
        return True

    for attempt in range(1, _DEFERRED_SUBMIT_MAX_RESUBMITS + 1):
        # The redelivery decision (box check + #496's direct-probe guard for
        # providers that opt in) lives in ``redeliver_dropped_message_with_boundary``
        # — shared, via its bool wrapper, with the synchronous step path (#562).
        redelivery_samples = DispatchBoundarySamples()
        already_started, redelivery_boundary = await asyncio.to_thread(
            redeliver_dropped_message_with_boundary,
            terminal_id,
            message,
            attempt,
            provider,
            registry=registry,
            sender_id=sender_id,
            orchestration_type=orchestration_type,
            boundary_samples=redelivery_samples,
            enter_on_paste_token=True,
            watch=paste_watch,
        )
        if already_started:
            return True
        # Same recency requirement as the first wait, measured from THIS attempt:
        # a resubmit that lands on a still-cached pre-dispatch COMPLETED must not
        # read as success, and neither may a status earned between the original
        # dispatch and this redelivery -- the previous wait already judged that
        # window and found nothing. The redelivery's own paste echo is inside the
        # new baseline, so it cannot pass for evidence either. Event-inbox
        # backends stay on the transition check (``None``); a skipped redelivery
        # returns no boundary and the current one is kept.
        #
        # A full re-send took its own two samples, so its wait gets the same
        # in-between check as the first one. Nothing else sets
        # ``redelivery_samples``, and a kept boundary has no earlier sample: the
        # previous wait already judged that send's window.
        redelivery_earlier: Optional[int] = None
        if redelivery_boundary is not None and dispatch_generation is not None:
            dispatch_generation = redelivery_boundary
            redelivery_earlier = redelivery_samples.earlier_if_resampled()
        if await started_after(dispatch_generation, redelivery_earlier):
            return True
        if redelivery_samples.bare_enter_sent:
            composer = await asyncio.to_thread(_capture_current_composer_region, terminal_id)
            # A provider that failed on the task also goes back to an empty prompt.
            # Leave that to the next attempt, whose re-send is refused on ERROR.
            if composer == "" and status_monitor.get_status(terminal_id) != TerminalStatus.ERROR:
                logger.info(
                    "First task to %s: the composer showed the task or its paste token before "
                    "the bare Enter and is empty after it; counting it as started rather than "
                    "typing it again",
                    terminal_id,
                )
                return True

    return False


# How long a first task waits for a terminal whose history can't be read (herdr-app).
_FIRST_TASK_HISTORY_WAIT_S = 600.0
_FIRST_TASK_HISTORY_RETRY_S = 5.0


def _dispatch_may_have_written(exc: BaseException) -> bool:
    """Whether a failed ``dispatch_input`` call may have typed into the pane.

    Read from the exception's type, as ``dispatch_input`` documents it: an
    ``InputNotSentError`` (a missing row is one) or a ``TerminalNotFoundError``
    means nothing was written, and a ``TerminalInputBlockedError`` is a guard
    refusal raised before the send. Any other exception came in or after the
    backend's send call, when some or all of the text may have reached the
    terminal.
    """
    return not isinstance(
        exc, (InputNotSentError, TerminalNotFoundError, TerminalInputBlockedError)
    )


def _schedule_deferred_init(
    provider_instance,
    terminal_id: str,
    initial_message: Optional[str],
    orchestration_type: Optional[OrchestrationType],
    registry: PluginRegistry | None,
    *,
    initial_caller_id: Optional[str] = None,
    delete_on_failure: bool | None = None,
    launch_plan: "LaunchPlan | None" = None,
    provider: Optional[str] = None,
    launch_uid: Optional[str] = None,
) -> asyncio.Task | None:
    """Kick off provider.initialize() in the background and, on success,
    deliver the initial message via dispatch_input.

    ``launch_uid`` is the id create_terminal gave this launch. The confirmed start
    and a failure are written to exactly that launch, whoever has the terminal id then.

    ``provider`` is the terminal's provider type (create_terminal passes it).
    For ``kiro_cli`` the passed identity check is recorded on the row right
    after ``initialize()`` returns and before the initial message is typed
    (#1074). A direct caller that leaves it out gets the same for a
    ``KiroCliProvider`` instance.

    Runs as an asyncio task on the running event loop so it doesn't block
    the caller. Because assign() has already returned success=True by the
    time this runs, a failure here must be made OBSERVABLE to the supervisor
    rather than silently swallowed — otherwise the supervisor waits forever
    on a callback that can never arrive and a later inspect 404s. On failure
    we notify the caller's inbox (best-effort) and then tear the worker down.

    ``TerminalInputBlockedError`` (the worker is parked on a WAITING_USER_ANSWER
    prompt right after init) is NOT a teardown case: the worker is alive and
    answerable via answer_user_prompt, so we leave it in place and only log.
    """

    is_kiro = (
        provider == ProviderType.KIRO_CLI.value
        if provider is not None
        else isinstance(provider_instance, KiroCliProvider)
    )
    provider_hint = ProviderType.KIRO_CLI.value if is_kiro else provider

    async def _run() -> None:
        caller_id: Optional[str] = initial_caller_id
        # Whether the first dispatch_input() returned, i.e. the task was pasted
        # at least once. A provider-exited refusal before that point means
        # nothing was typed; one after it (a refused resubmit) means the task
        # went into the pane at least once (twice if an earlier re-send went
        # through) and its delivery and effect are not confirmed (#1018 review
        # round 2, P3).
        task_dispatched = False
        # Whether the first dispatch_input() was entered. With
        # ``_dispatch_may_have_written`` this tells a failure inside it that may
        # have typed the task (in or after the backend's write, before it
        # returned) from one that provably typed nothing (#882).
        first_dispatch_started = False
        try:
            await provider_instance.initialize()
            if is_kiro:
                # Before anything else is written for this terminal and before
                # the initial dispatch_input: until this succeeds the row reads
                # False and no input reaches the pane (#1074).
                await _record_kiro_identity_verified(terminal_id, provider_instance)
                await _audit_kiro_attestation(terminal_id, provider_instance)
            confirm_launch_started(launch_uid)
            shell_command = provider_instance.shell_baseline
            if isinstance(shell_command, str) and shell_command:
                update_terminal_shell_command(terminal_id, shell_command)
            runtime_variant = getattr(provider_instance, "runtime_variant", None)
            if isinstance(runtime_variant, str) and runtime_variant:
                update_terminal_provider_variant(terminal_id, runtime_variant)
            if initial_message:
                # For assign/handoff the sender is the CALLER (the supervisor),
                # not this MCP server; _assign_impl on the MCP-server side already
                # embedded the callback instructions into initial_message. The
                # deferred path is also reached from POST /sessions?initial_message=
                # (session_service.create_session), which has no supervisor and no
                # orchestration_type requirement on its caller.
                # We still pass sender_id=caller_id if present in DB metadata
                # so plugin events see it.
                metadata = await asyncio.to_thread(get_terminal_metadata, terminal_id)
                if metadata:
                    caller_id = metadata.get("caller_id")
                # Round-3 review fix (call-me-ram): a raw POST /sessions caller that
                # supplies initial_message with no orchestration_type previously sailed
                # straight past send_input's WAITING_USER_ANSWER guard entirely -- the
                # guard fires only for input carrying an OrchestrationType (every
                # member, derived from the enum since #896), so an unstated type meant
                # no protection at all against pasting the initial task into a live
                # choice prompt. Every call that reaches THIS function is by
                # construction an unattended initial-task delivery (never an interactive
                # human answer -- those go through answer_user_prompt's own separate
                # /terminals/{id}/input call, which never routes through
                # _schedule_deferred_init), so defaulting an unstated orchestration_type
                # to ASSIGN here is always correct and cannot affect answer_user_prompt.
                effective_orchestration_type = orchestration_type or OrchestrationType.ASSIGN
                # dispatch_input is blocking tmux I/O — off the loop so it can't
                # freeze the server for concurrent requests.
                # Event-inbox backends (herdr) derive status on demand and have no
                # output generation, so their recency check is a TRANSITION from
                # the reading immediately before dispatch (round-9 P1; see
                # _wait_for_post_dispatch_start). Sampled here, with nothing yet
                # sent, so it is the last pre-dispatch value by construction.
                # Pipe-pane backends do not use it; their gate is the stamped
                # output generation.
                pre_dispatch_status: Optional[TerminalStatus] = None
                if get_backend().supports_event_inbox():
                    pre_dispatch_status = await asyncio.to_thread(
                        status_monitor.get_status, terminal_id
                    )
                boundary_samples = DispatchBoundarySamples()
                first_dispatch_started = True
                give_up = time.monotonic() + _FIRST_TASK_HISTORY_WAIT_S
                while True:
                    try:
                        dispatch_boundary = await asyncio.to_thread(
                            dispatch_input,
                            terminal_id,
                            initial_message,
                            registry=registry,
                            sender_id=caller_id,
                            orchestration_type=effective_orchestration_type,
                            boundary_samples=boundary_samples,
                        )
                        break
                    except HistoryUnavailableError:  # nothing typed: the task waits
                        if time.monotonic() >= give_up:
                            raise
                        await asyncio.sleep(_FIRST_TASK_HISTORY_RETRY_S)
                task_dispatched = True
                # The pending mark is deliberately NOT released here.
                #
                # Round-4 review (haofeif), P1. An earlier revision cleared it at
                # this dispatch boundary, reasoning that a keystroke had been
                # issued so a poller's evidence was now downstream of the send. It
                # isn't. dispatch_input only calls status_monitor.notify_input_sent(),
                # which ARMS the next transition without changing the cached
                # status (a provider with assume_processing_on_dispatch, such as
                # Vibe, gets an optimistic PROCESSING that is no evidence either).
                # The status a poller reads right after this line is therefore
                # still the pre-send IDLE, and stays that way until the agent's
                # first output chunk is detected. The
                # reviewer measured ~1.4s of it against a real worker; the
                # regression test here reproduced 0.93s. Either way it is far
                # longer than idle_stable_polls samples, so releasing at this line
                # only moved the false-completion window from before the send to
                # after it.
                #
                # _run's outer ``finally`` releases it instead, which is reached
                # only after _confirm_worker_started_or_resubmit has observed a
                # status in _DEFERRED_STARTED_STATUSES. That set includes
                # COMPLETED, so holding the mark across the confirm window does
                # NOT hide a genuine early completion (the concern that motivated
                # releasing here): confirm returns as soon as the completion is
                # visible, and the mark lifts with it.
                #
                # Cost of the change: when NO started status is ever observed the
                # mark is now held for the confirm loop's whole budget
                # (_DEFERRED_SUBMIT_CONFIRM_TIMEOUT x (1 + max resubmits) = ~32s)
                # instead of being dropped at dispatch. That is inside `cao
                # launch`'s 420s headless budget, and the worker is torn down at
                # the end of it anyway, so UNKNOWN is the honest reading for a
                # delivery we cannot confirm.
                # Delivery can be silently dropped (Enter swallowed / paste lost)
                # when the TUI isn't input-ready. Confirm the worker actually
                # started and re-submit if not; if it never starts, surface the
                # failure so the supervisor re-routes instead of waiting forever.
                # The output generation at the dispatch boundary, captured INSIDE
                # dispatch_input between arming the monitor and sending the first
                # key. Confirmation requires the generation to exceed it, i.e. real
                # output arrived after the send -- so a COMPLETED cached during
                # provider startup can no longer read as this task starting.
                # It is not sampled here, after the send returned: send_keys'
                # submit delay is long enough for a fast worker to emit and
                # complete, and a baseline taken afterwards would contain that
                # output and reject the genuine completion (reviewer-reproduced).
                #
                # None for event-inbox backends (herdr): they run no FIFO reader,
                # so the generation never advances from output and the requirement
                # could never be met -- every resubmit would burn and the worker
                # would be torn down. Their status is derived on demand instead, so
                # there is no stale cached value for the gate to protect against.
                dispatch_generation = (
                    None if get_backend().supports_event_inbox() else dispatch_boundary
                )
                paste_watch = _PasteWatch()
                started = await _confirm_worker_started_or_resubmit(
                    terminal_id,
                    initial_message,
                    registry,
                    caller_id,
                    # Same guard-eligible default as the initial dispatch_input above --
                    # a resubmit is still an unattended initial-task delivery, so it
                    # must not silently drop back to the unguarded original type.
                    effective_orchestration_type,
                    provider=provider_instance,
                    dispatch_generation=dispatch_generation,
                    pre_dispatch_status=pre_dispatch_status,
                    # The sample from before the send was prepared, when the
                    # backend also took one at the pane write. See the docstring.
                    earlier_dispatch_generation=(
                        boundary_samples.earlier_if_resampled()
                        if dispatch_generation is not None
                        else None
                    ),
                    watch=paste_watch,
                )
                # Strict execution-evidence providers (currently Kimi) do not
                # accept cached PROCESSING/COMPLETED as pickup proof. Their
                # direct probe does, however, stop redelivery on a provider
                # ERROR that appears after dispatch: replaying the task cannot
                # fix a rejected model/session and only repeats side effects.
                # Surface that failure to stock-CAO callers instead of silently
                # treating ERROR as a successful start, but keep the terminal
                # alive so external observers (including Bridge) can inspect
                # the actual provider error rather than racing a teardown/404.
                if started and getattr(provider_instance, "requires_execution_evidence", False):
                    current_status = await asyncio.to_thread(status_monitor.get_status, terminal_id)
                    if current_status == TerminalStatus.ERROR:
                        provider_error_message: str | None = None
                        if isinstance(provider_instance, BaseProvider):
                            try:
                                error_buffer = status_monitor.get_buffer(terminal_id)
                                provider_error_message = await asyncio.to_thread(
                                    provider_instance.get_error_message, error_buffer
                                )
                            except Exception as exc:  # noqa: BLE001 - detail is diagnostic only
                                logger.debug(
                                    "Could not extract provider error detail for %s: %s",
                                    terminal_id,
                                    exc,
                                )
                        logger.error(
                            "Deferred init for %s: provider entered ERROR after task delivery.",
                            terminal_id,
                        )
                        _bind_decision_launch(launch_plan, launch_status="launch_failed")
                        await _surface_deferred_init_failure(
                            terminal_id,
                            kind="provider_error_after_delivery",
                            message=provider_error_message
                            or (
                                f"Worker {terminal_id} accepted the assigned task but the "
                                "provider entered ERROR before producing a result. Correct "
                                "the provider/model configuration and re-assign the task."
                            ),
                            registry=registry,
                            typed=task_dispatched,
                            delete_on_failure=delete_on_failure,
                            launch_uid=launch_uid,
                        )
                        return
                if not started:
                    _bind_decision_launch(launch_plan, launch_status="launch_failed")
                    logger.error(
                        "Deferred init for %s: worker never started after "
                        "resubmits; delivery not confirmed (the task was typed at "
                        "least once).",
                        terminal_id,
                    )
                    box_note = ""
                    if paste_watch.seen:
                        box_note = (
                            " Its input box held the task or other text, which CAO did not "
                            "paste over."
                        )
                        kept = delete_on_failure is False or (
                            delete_on_failure is None
                            and not await asyncio.to_thread(
                                _deferred_failure_delete_worker, terminal_id
                            )
                        )
                        if kept:
                            box_note += (
                                " Check and clear that box before re-assigning, or the task "
                                "may run twice."
                            )
                    await _surface_deferred_init_failure(
                        terminal_id,
                        kind="task_not_started",
                        message=(
                            f"Worker {terminal_id} received the assigned task but "
                            f"never started processing (input not accepted after "
                            f"retries). Re-assign the task after correcting the provider "
                            "or delivery state." + box_note
                        ),
                        registry=registry,
                        typed=task_dispatched,
                        delete_on_failure=delete_on_failure,
                        launch_uid=launch_uid,
                    )
                    return
                # Post-dispatch evidence observed (and, for strict providers, no
                # ERROR behind it): the delivery is confirmed. Persist it BEFORE the
                # in-memory mask lifts in ``finally`` so a client that reads
                # delivered never sees an unmasked status first (#566).
                await asyncio.to_thread(_persist_initial_delivery, terminal_id, "delivered")
                # The task is in the worker now, so its waiting callers may be
                # owed a forward once it goes idle. Before this point an idle
                # worker has not seen the task and must not trigger one.
                await asyncio.to_thread(mark_assign_edges_delivered, terminal_id)
            await _clear_deferred_init_external_owner(terminal_id)
        except _ProviderTaskRefused as e:
            _bind_decision_launch(launch_plan, launch_status="launch_failed")
            await _surface_deferred_init_failure(
                terminal_id,
                kind="provider_error_after_delivery",
                message=f"The provider refused the first task for worker {terminal_id}. {e}",
                registry=registry,
                typed=task_dispatched,
                delete_on_failure=delete_on_failure,
                launch_uid=launch_uid,
            )
        except ProviderExitedInputBlockedError as e:
            # Caught BEFORE the TerminalInputBlockedError branch below, whose
            # "alive, parked on a prompt, keep it" handling is wrong for this
            # case (#1018 review, P2-2): the delivery guard refused because the
            # provider process is gone -- status ERROR, or the pane's foreground
            # process is the pre-launch shell again. There is no prompt to
            # answer (answer_user_prompt refuses, the status is not
            # WAITING_USER_ANSWER), a re-send is refused the same way, and the
            # pane is a bare shell. Treat it as the startup failure it is: tear
            # the worker down and tell the caller the provider exited.
            #
            # Two refusals land here and they must not be described the same
            # way (#1018 review round 2, P3). Before the first dispatch_input()
            # returned, nothing was typed. After it -- the confirm loop's
            # resubmit was refused -- the task was pasted at least once (twice
            # if an earlier re-send went through), into the provider or, if it
            # stopped inside the check-then-send window, into the shell, and the message must not invite the supervisor to
            # assign it again as if it never ran. The guard's own text says
            # "may have exited" for the ERROR case; neither message claims more.
            if task_dispatched:
                kind = "provider_exited_after_dispatch"
                detail = (
                    f"Worker {terminal_id} provider process stopped after the task had been "
                    "typed into the worker's pane at least once; a re-delivery was refused. "
                    "Its delivery and effect are not confirmed: inspect the worker's output "
                    f"before assigning it again. {e}"
                )
            else:
                kind = "provider_exited"
                detail = (
                    f"Worker {terminal_id} provider process exited before the task could be "
                    f"delivered; nothing was typed into the pane. {e}"
                )
            logger.error("Deferred init for terminal %s: %s", terminal_id, detail)
            await _surface_deferred_init_failure(
                terminal_id,
                kind=kind,
                message=detail,
                exception_type=type(e).__name__,
                registry=registry,
                typed=task_dispatched,
                delete_on_failure=delete_on_failure,
                launch_uid=launch_uid,
            )
        except TerminalInputBlockedError as e:
            # The worker initialized but is parked on an interactive prompt
            # (WAITING_USER_ANSWER). It is alive and can be driven via
            # answer_user_prompt — do NOT delete it. Just surface the state to
            # the supervisor so it knows delivery is pending on a prompt.
            #
            # One case cannot be driven that way (#896): the native-status pane
            # check found the dialog and the reported status is not
            # waiting_user_answer, so answer_user_prompt refuses. Both texts
            # below then name the remedy that works, answering in the terminal.
            #
            # Two refusals land here, as with ProviderExitedInputBlockedError
            # above. Before the first dispatch_input() returned, nothing was
            # typed. After it -- a resubmit of the confirm loop was refused --
            # the task went into the pane at least once (twice if an earlier
            # re-send went through), so none of the texts below may say it was
            # not delivered, or the supervisor sends it again (#882). The kind stays waiting_user_answer either way: the worker
            # is alive and the remedy (answer the prompt) is the same, and the
            # CLI already reports this kind as "not confirmed", never as "not
            # delivered" (utils/terminal.py).
            unreported = e.dialog_unreported_by_status
            if task_dispatched:
                log_state = "task typed into the pane at least once, re-send refused"
            else:
                log_state = "task not yet delivered"
            # No prompt is open: the header names another agent, or none (#1135).
            header_refusal = e.reason in (
                TerminalInputBlockedReason.AGENT_CHANGED,
                TerminalInputBlockedReason.IDENTITY_PENDING,
            )
            remedy = "an answer in the terminal" if unreported else "answer_user_prompt"
            logger.warning(
                "Deferred init for terminal %s: worker refused input (%s); %s. "
                "Leaving worker alive for %s. (%s)",
                terminal_id,
                e.reason.value if e.reason else "no reason given",
                log_state,
                "someone to check which agent it runs" if header_refusal else remedy,
                e,
            )
            await _clear_deferred_init_external_owner(terminal_id)
            # Not a deferred_init_failure (the worker is alive and answerable), but
            # the initial message was not confirmed and a client waiting on the
            # outcome must learn that rather than watch WAITING_USER_ANSWER until
            # its deadline (round-9 P1, --async durability).
            if task_dispatched:
                delivery_state = (
                    f"Worker {terminal_id} is waiting on an interactive prompt; the initial "
                    "message was typed into the worker's pane at least once and a re-send was "
                    "refused. Its delivery and effect are not confirmed. "
                )
                notice_state = (
                    f"Worker {terminal_id} is waiting on an interactive prompt; the assigned "
                    "task was typed into the worker's pane at least once and a re-send was "
                    "refused, so its delivery and effect are not confirmed. "
                )
                delivery_remedy = (
                    "Answer the prompt in the terminal itself (attach), then check the "
                    "worker's output before sending the task again. "
                    f"{_PANE_CHECK_ANSWER_USER_PROMPT_NOTE}"
                    if unreported
                    else "Answer the prompt (answer_user_prompt, or attach), then check the "
                    "worker's output before sending the task again."
                )
                notice_resend = (
                    " check the worker's output before re-sending the task yourself (e.g. via "
                    "send_message) -- it is not automatically re-delivered once the prompt is "
                    "answered."
                )
            else:
                delivery_state = (
                    f"Worker {terminal_id} is waiting on an interactive prompt; the initial "
                    "message was not delivered. "
                )
                notice_state = (
                    f"Worker {terminal_id} is waiting on an interactive prompt; the "
                    "assigned task has not been delivered. "
                )
                delivery_remedy = (
                    "Answer the prompt in the terminal itself (attach), then send "
                    f"the task again. {_PANE_CHECK_ANSWER_USER_PROMPT_NOTE}"
                    if unreported
                    else "Answer the prompt (answer_user_prompt, or attach), then "
                    "send the task again."
                )
                notice_resend = (
                    " re-send the task yourself (e.g. via "
                    "send_message) -- it is not automatically re-delivered once the "
                    "prompt is answered."
                )
            kind = "waiting_user_answer"
            message = delivery_state + delivery_remedy
            notice = (
                notice_state
                + (
                    "The prompt has to be answered in the worker's terminal itself "
                    f"(attach to it). {_PANE_CHECK_ANSWER_USER_PROMPT_NOTE} Once it "
                    "is answered,"
                    if unreported
                    else "Use answer_user_prompt to clear the prompt, then"
                )
                + notice_resend
            )
            if header_refusal and e.reason:
                kind = e.reason.value
                message = notice = f"The first task was refused ({log_state}). {e}"
                if task_dispatched:
                    # The refusal's own text says "did not type" and "send again". That is
                    # true for the re-send only: the task itself is in the pane (#882).
                    why = "CAO cannot read which Kiro agent is running"
                    if e.reason == TerminalInputBlockedReason.AGENT_CHANGED:
                        why = "the terminal now runs another Kiro agent"
                        if isinstance(e.__cause__, KiroAgentIdentityError):
                            why += f", '{e.__cause__.observed}' and not '{e.__cause__.agent}'"
                    message = notice = (
                        f"The first task was typed into worker {terminal_id}'s pane at least "
                        "once, but CAO could not confirm that it started, and a retry was "
                        f"refused: {why}. The task may still be in the input box, or it may "
                        "have run. Check the input box and the worker's output before you send "
                        "the task again."
                    )
            await asyncio.to_thread(
                _persist_initial_delivery,
                terminal_id,
                "failed",
                kind=kind,
                message=message,
                typed=task_dispatched,
            )
            await asyncio.to_thread(
                _notify_caller_of_deferred_failure,
                terminal_id,
                notice,
                registry,
                delete_worker=False,
            )
        except asyncio.CancelledError:
            _bind_decision_launch(launch_plan, launch_status="launch_failed")
            raise
        except Exception as e:
            _bind_decision_launch(launch_plan, launch_status="launch_failed")
            # exc_info=True preserves the traceback for debugging; {e!r} avoids
            # newline/control-character injection into logs and the inbox message
            # (the exception text can contain provider-supplied content).
            logger.error(
                "Deferred init for terminal %s failed: %r.",
                terminal_id,
                e,
                exc_info=True,
            )
            # Whether the runtime is reclaimed is decided from the row, not from
            # this exception's class (#1074): a Kiro pane whose identity check
            # never passed (a refusal, a timeout before the header was read, a
            # failed marker write) is untrusted whatever ended its init. Only
            # this path passes the provider hint, for a row that cannot be read:
            # the other failures above happen after the check was recorded.
            # The task may be in the pane when the first dispatch_input() raised
            # in or after its write: it says so through the exception's type.
            may_be_typed = task_dispatched or (
                first_dispatch_started and _dispatch_may_have_written(e)
            )
            await _surface_deferred_init_failure(
                terminal_id,
                kind="provider_init_error",
                message=f"Worker {terminal_id} failed to initialize: {e}",
                exception_type=type(e).__name__,
                registry=registry,
                typed=may_be_typed,
                delete_on_failure=delete_on_failure,
                launch_uid=launch_uid,
                provider_hint=provider_hint,
                rule=_kiro_refusal_rule(e),
            )
        finally:
            # The single release point for every path, and on the happy path the
            # first moment a completion poller's evidence is genuinely downstream
            # of the send: reached only once _confirm_worker_started_or_resubmit
            # has seen PROCESSING, COMPLETED or WAITING_USER_ANSWER.
            #
            # It also covers every abnormal exit, so a terminal can never be left
            # permanently masked: initialize() raising, send_input raising
            # TerminalInputBlockedError (the pane is parked on a prompt — the
            # terminal is then honestly WAITING_USER_ANSWER and the operator has
            # to see it), the worker never starting after all resubmits, or the
            # loop being torn down. Idempotent, so double-clearing is harmless.
            _clear_initial_delivery_pending(terminal_id)
            # Init has ended in this process: an unverified Kiro row is now
            # refused permanently, not as pending (#1074).
            _clear_identity_check_in_flight(terminal_id)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.error(f"Deferred init for {terminal_id}: no running event loop; init skipped")
        _clear_deferred_init_external_owner_active(terminal_id)
        _clear_identity_check_in_flight(terminal_id)
        return None
    # Mirrors _run's own ``if initial_message`` condition: defer_init is also used
    # with no message at all (see the create_terminal call site), and there is
    # nothing pending to mask on that path.
    #
    # Set here rather than inside _run so the mark is established by the time this
    # function returns — the point at which the message has been accepted and the
    # caller is free to start polling. That keeps the invariant independent of when
    # the event loop first schedules _run instead of relying on it winning a race.
    if initial_message:
        _mark_initial_delivery_pending(terminal_id)
    # Only _run's finally releases the mark, so a create_task that raises would
    # leave it set with nothing left to clear it — create_terminal's own exception
    # cleanup does not know about this mark. Cheap to close, so closed.
    #
    # Deliberately NOT claiming the obvious trigger: "the loop closed between the
    # check above and this line" cannot happen. get_running_loop() only succeeds
    # on the loop thread, so reaching here means we ARE the running loop, and
    # loop.close() on a running loop raises "Cannot close a running event loop".
    # What remains is the unglamorous set: _run() not being a coroutine
    # (programming error), MemoryError, or a KeyboardInterrupt landing in the gap.
    #
    # Known and deliberately unguarded: after loop.stop(), create_task SUCCEEDS
    # and the coroutine is never run, so the mark leaks with nothing raised for
    # this to catch. That only arises while the loop is being torn down, and
    # _pending_initial_delivery is module state that dies with the process, so
    # there is nothing for it to leak into. Guarding it would mean a shutdown hook
    # for state that cannot outlive shutdown.
    # BaseException rather than Exception is deliberate, and matches the rollback
    # guards at :415 and :796. KeyboardInterrupt is one of the two realistic
    # triggers named above and is not an Exception subclass, so narrowing this
    # would skip the case it exists for. The bare ``raise`` leaves shutdown
    # semantics intact — this only cleans up on the way past.
    coro = _run()
    try:
        task = loop.create_task(coro)
    except BaseException:
        # The coroutine object exists but was never handed to a task, so close it
        # or the interpreter warns "coroutine was never awaited" when it is GC'd.
        coro.close()
        # Only clear what this call may have set: with no initial_message no mark
        # was taken, and an unconditional discard would be reaching for state this
        # call does not own.
        if initial_message:
            _clear_initial_delivery_pending(terminal_id)
        _clear_identity_check_in_flight(terminal_id)
        raise
    if delete_on_failure is False:
        # Direct callers of this private scheduler may not have come through
        # create_terminal's pre-insert fence. Marking again is idempotent.
        _mark_deferred_init_external_owner_active(terminal_id)
    if is_kiro:
        # The same for the identity check, so a direct caller's input during
        # init is refused as pending. Idempotent.
        _mark_identity_check_in_flight(terminal_id)
    _deferred_init_tasks.add(task)

    def _on_done(done_task: asyncio.Task) -> None:
        _deferred_init_tasks.discard(done_task)
        _clear_deferred_init_external_owner_active(terminal_id)
        # A task cancelled before its first step never reaches _run's finally.
        _clear_identity_check_in_flight(terminal_id)

    task.add_done_callback(_on_done)
    return task


def memory_sidecar_refusal(
    primary: Terminal,
    *,
    provider: str,
    sidecar_profile: str = "memory_manager",
    working_directory: Optional[str] = None,
) -> Optional[str]:
    """Why the ``memory_manager`` sidecar would be refused under ``primary``, or ``None``.

    The sidecar is created with ``delegating_terminal_id=primary.id`` and so is
    bounded by the primary's RECORDED ceiling in Step 0c. Its profile resolves
    (``role: supervisor``, no ``allowedTools``) to ``@cao-mcp-server, fs_read,
    fs_list``, which a narrow primary (``workflow_scout`` lacks ``fs_list``; a
    profile with an explicit ``allowedTools`` list lacks ``@cao-mcp-server``)
    does not cover. ``POST /sessions`` asks this BEFORE scheduling the
    background create so the refusal reaches the operator in the response
    instead of only a server log line. Same comparator, same text as the
    refusal the create would raise. Returns ``None`` when the sidecar fits, and
    also when the primary's ceiling is not readable from the response (no
    ``delegate_tools`` and no ``allowed_tools``): then the create itself decides
    and logs, exactly as before.

    On ``kiro_cli`` the create's Step 1c agent check is asked too, from the
    sidecar's ``working_directory`` and the primary session's env, as the create
    would run it (#1074). Blocking file I/O: callers to_thread it.
    """
    refusal = _memory_sidecar_ceiling_refusal(primary, sidecar_profile)
    if refusal is None and provider == ProviderType.KIRO_CLI.value:
        try:
            require_kiro_agent_resolves(
                sidecar_profile,
                _resolve_working_directory(working_directory),
                get_session_env(primary.session_name),
            )
        except KiroAgentIdentityError as exc:
            refusal = (
                f"{exc} The memory_manager sidecar (`cao launch --memory`, "
                "memory_manager=true) was not launched."
            )
        except Exception:  # noqa: BLE001  (an unusable cwd is the create's problem)
            return None
    return refusal


def _memory_sidecar_ceiling_refusal(primary: Terminal, sidecar_profile: str) -> Optional[str]:
    """The delegation-ceiling half of ``memory_sidecar_refusal``."""
    ceiling = (
        primary.delegate_tools if primary.delegate_tools is not None else primary.allowed_tools
    )
    if ceiling is None:
        return None
    try:
        profile, _ = agent_profiles.load_launch_profile(sidecar_profile)
    except Exception:  # noqa: BLE001  (an unresolvable sidecar profile is the create's problem)
        return None
    if not isinstance(profile, AgentProfile):
        return None
    from cli_agent_orchestrator.agent_plugins.mcp_delivery import grantable_server_names
    from cli_agent_orchestrator.utils.tool_mapping import resolve_allowed_tools

    sidecar_tools = resolve_allowed_tools(
        profile.allowedTools, profile.role, grantable_server_names(profile)
    )
    excess = delegation.tools_exceeding(sidecar_tools, ceiling)
    if not excess:
        return None
    return delegation.describe_rejection(
        parent_id=primary.id,
        parent_profile=primary.agent_profile,
        child_profile=sidecar_profile,
        excess=excess,
        ceiling=ceiling,
    ) + (
        " The memory_manager sidecar (`cao launch --memory`, memory_manager=true) needs a primary whose delegation "
        "ceiling covers @cao-mcp-server, fs_read and fs_list; it was not launched."
    )


def callback_terminal_id_for_session(session_name: Optional[str]) -> Optional[str]:
    """Return the cross-node creator recorded for ``session_name``, if any.

    A worker placed here from another node (``assign``/``handoff`` with
    ``target_host``) has ``caller_id`` None, because its supervisor has no row
    on this node. What it does have is ``CAO_CALLBACK_TERMINAL_ID`` in the
    session env the supervisor injected at creation (persisted via
    ``set_session_env``). ``get_terminal`` publishes it as
    ``callback_terminal_id`` so the supervisor's own MCP server can recognise
    its worker when it deletes it through ``target_host``. The store is
    process-local, so after a cao-server restart this is None again; the
    ``caller_id`` branch of the same check is unaffected by that.
    """
    if not session_name:
        return None
    try:
        return get_session_env(str(session_name)).get(CALLBACK_TERMINAL_ID_ENV) or None
    except Exception as exc:  # noqa: BLE001 — a missing creator must not break reads
        logger.warning(f"Failed to read callback terminal id for session {session_name}: {exc}")
        return None


def status_of_row(
    row: Dict[str, Any], read_observed: Callable[[], Optional[TerminalStatus]]
) -> Optional[str]:
    """The reported status of a listing row, given where the OBSERVED status comes from.

    The rules ``get_terminal`` shares with every snapshot, kept in one place so a source other than
    the monitor's cache (``GET /needs-you`` on a Herdr backend reads the latest status row) cannot
    drift from them:

    - a durable deferred-init failure marker on the row is ``error``, whatever was observed (the
      marker is authoritative), and ``read_observed`` is then not called;
    - no observation is ``None``;
    - an external-owner ``error`` with no marker yet is published as ``unknown``, the non-final
      verdict ``get_terminal`` gives in that window;
    - otherwise the observation, masked by :func:`reported_status` while the initial message is
      still undispatched (a completable status reads ``unknown``; waiting is never masked).
    """
    terminal_id = row.get("id")
    if not isinstance(terminal_id, str) or not terminal_id:
        return None
    if isinstance(row.get("deferred_init_failure"), dict):
        return TerminalStatus.ERROR.value
    observed = read_observed()
    if observed is None:
        return None
    if observed == TerminalStatus.ERROR and row.get("deferred_init_external_owner"):
        return TerminalStatus.UNKNOWN.value
    return reported_status(terminal_id, observed).value


def live_status_of_row(row: Dict[str, Any]) -> Optional[str]:
    """The last applied status of a listing row, read from memory only.

    This is **not** a copy of what ``get_terminal`` reports; it is the cheap reading a
    snapshot rebuilt on every event can afford: no re-detection, no pane capture, no file
    or database read. It follows ``get_terminal`` where it can from memory:

    - a durable deferred-init failure marker on the row is ``error`` (the marker is
      authoritative, whatever the monitor last saw);
    - otherwise the monitor's last applied status (``StatusMonitor.cached_status``), masked
      by ``reported_status`` while the initial message is still undispatched;
    - an external-owner ``error`` with no marker yet is published as ``unknown``, the
      non-final verdict ``get_terminal`` gives in that window.

    It differs from ``get_terminal`` in these ways:

    - ``get_status`` flips a cached IDLE/COMPLETED to PROCESSING while a native swarm is
      pending, and re-detects a cached PROCESSING/WAITING from the buffer (with the #558
      ``capture-pane`` recovery). This does neither, so a stuck PROCESSING keeps its last
      reading until something calls ``get_status``.
    - A terminal never observed is ``None`` (a null in the snapshot) where ``get_terminal``
      says ``unknown``. The dashboard shows both as unknown.
    - It does not read the fallback failure sidecar (a file) or the retention override that
      needs the row again, so those two edge cases read ``unknown`` here where
      ``get_terminal`` may not.
    """
    return status_of_row(row, lambda: status_monitor.cached_status(str(row["id"])))


def with_live_status(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Copies of ``rows`` with ``status`` set from :func:`live_status_of_row` (O(rows))."""
    return [{**row, "status": live_status_of_row(row)} for row in rows]


def get_terminal(terminal_id: str) -> Dict:
    """Get terminal data.

    Raises:
        ValueError: the terminal has no stored row.
        TerminalRecordCorruptError: the row exists but cannot be read.
    """
    try:
        metadata = get_terminal_metadata(terminal_id)
        if not metadata:
            raise ValueError(f"Terminal '{terminal_id}' not found")

        public_metadata = metadata.get("metadata")
        deferred_failure = get_deferred_init_failure(
            terminal_id, metadata.get("deferred_init_failure")
        )

        # Deferred init can fail before provider status becomes meaningful. The
        # DB-backed failure marker is authoritative and survives server restart,
        # unlike StatusMonitor's in-memory latch.
        if deferred_failure is not None:
            status = TerminalStatus.ERROR.value
            # A durable failure marker is not earned from terminal output, so it
            # carries no generation; a client must not be able to read it as
            # evidence for the send it just made. ERROR is honoured by the CLI
            # gate whatever the generations say, so the counter is not needed.
            status_generation: Optional[int] = None
            output_generation: Optional[int] = None
        else:
            # Read the status and the generation it was earned at as one pair
            # (status_observation), not two separate lock acquisitions -- a
            # detector applying this turn's PROCESSING between two separate
            # reads would otherwise pair the previous turn's COMPLETED with
            # the new turn's generation, defeating the #735 gate it feeds.
            observation = status_monitor.status_observation(terminal_id)
            observed_status = observation.status
            status_generation = observation.output_generation
            # The current counter, read AFTER the observation so it is never
            # older than the stamp it is reported with. It is the same counter the
            # stamp and ``dispatch_input``'s boundary are counted in (the screen
            # generation: a chunk that changes no cell does not move it), so the
            # three can be compared. It lets a client tell
            # "nothing has landed since my send" from "output landed but the
            # status was never re-earned" -- the latch does not re-stamp
            # COMPLETED -> COMPLETED or the COMPLETED -> IDLE -> COMPLETED
            # round trip, so a fast turn can finish with the stamp still at
            # the previous turn's value, and a client that refused that reading
            # unconditionally waited out its whole timeout (#735 review, P2-2).
            # None exactly when the stamp is None (event-inbox backends).
            output_generation = (
                None if status_generation is None else status_monitor.output_generation(terminal_id)
            )
            # External deferred initialization has a short two-phase window:
            # the provider can render ERROR before the background init task has
            # durably written ``deferred_init_failure``. Publishing that
            # transient ERROR lets an external observer settle a generic
            # failure and delete the terminal before the structured detail is
            # visible. Keep the public verdict non-final until the marker (or
            # fallback sidecar) exists; the init task reads StatusMonitor
            # directly and is therefore not blocked by this API-facing gate.
            # A success sidecar overrides a stale ownership bit after a DB
            # outage; the retention helper honors it and repairs the bit when
            # possible, so later ordinary provider errors remain visible.
            if (
                metadata.get("deferred_init_external_owner")
                and observed_status == TerminalStatus.ERROR
                and should_retain_deferred_failure_tombstone(terminal_id, metadata)
            ):
                status = TerminalStatus.UNKNOWN.value
            else:
                status = reported_status(terminal_id, observed_status).value

        telemetry = telemetry_launch.coverage_of(terminal_id)

        # #1225: a kept child (terminal.keep_finished) shows when its window ends.
        # Best-effort: an unreadable keep mark must not fail a status read.
        try:
            kept = get_kept_terminal(terminal_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("get_terminal: keep mark of %s unreadable: %s", terminal_id, exc)
            kept = None

        return {
            "id": metadata["id"],
            "name": metadata["tmux_window"],
            "provider": metadata["provider"],
            "session_name": metadata["tmux_session"],
            "agent_profile": metadata["agent_profile"],
            **(
                {"memory_briefing": metadata["memory_briefing"]}
                if metadata.get("memory_briefing") is not None
                else {}
            ),
            "model": metadata.get("model"),
            "model_honored": metadata.get("model_honored"),
            "ephemeral": metadata.get("ephemeral", False),
            "caller_id": metadata.get("caller_id"),
            "callback_terminal_id": callback_terminal_id_for_session(metadata["tmux_session"]),
            "allowed_tools": metadata.get("allowed_tools"),
            "delegate_tools": metadata.get("delegate_tools"),
            "engine": metadata.get("engine"),
            # As stored, None included (#1131): None is a non-Kiro or legacy row,
            # never coerced to False.
            "identity_verified": metadata.get("identity_verified"),
            "group": metadata.get("group"),
            "metadata": public_metadata,
            "description": metadata.get("description"),
            "deferred_init_failure": deferred_failure,
            "initial_delivery": metadata.get("initial_delivery"),
            "session_incarnation_id": metadata.get("session_incarnation_id"),
            "launch_uid": metadata.get("launch_uid"),
            "status": status,
            "status_generation": status_generation,
            "output_generation": output_generation,
            **history_notice(terminal_id),
            "kept": kept is not None,
            "kept_until": kept["kept_until"] if kept is not None else None,
            "last_active": metadata["last_active"],
            **({"telemetry": telemetry} if telemetry else {}),
        }

    except Exception as e:
        logger.error(f"Failed to get terminal {terminal_id}: {e}")
        raise


def update_group(terminal_id: str, group: Optional[List[str]]) -> bool:
    """Replace a terminal's group array.

    Used by consumers whose own grouping can change after a terminal already
    exists (e.g. harness-control folder/project reassignment) so ``group``
    doesn't go stale (#432). ``None``/``[]`` opts the terminal back out of
    discovery.

    Returns:
        False if the terminal does not exist, True otherwise.
    """
    return update_terminal_group(terminal_id, group)


def update_metadata(terminal_id: str, metadata: Optional[Dict[str, Any]]) -> bool:
    """Replace a terminal's free-form metadata dict.

    Whole-dict replace, not a merge: concurrent calls are last-write-wins
    (tedswinyar, PR #433 review). Acceptable for this field -- callers should
    re-send the full intended dict each time rather than assuming a partial
    update accumulates on top of a prior one.

    Returns:
        False if the terminal does not exist, True otherwise.
    """
    return update_terminal_metadata(terminal_id, metadata)


def list_siblings(
    caller_id: str, depth: Optional[int] = None, cross_session: bool = False
) -> List[Dict[str, Any]]:
    """Resolve ``caller_id``'s own group and return matching sibling terminals.

    Depth is clamped server-side to ``[1, len(caller_group)]`` (#432): it can
    never be widened past the caller's own group length, and an explicit 0 is
    rejected by the API layer's query-param validation before this is ever
    called (never silently reinterpreted as an unscoped, all-terminals
    query). ``depth=None`` defaults to the caller's full own group length —
    the widest scope the caller is allowed to see.

    A caller with no group set finds no siblings (participates in no
    discovery, per #432) rather than erroring.

    Session-scoped by default (issue #432 design discussion): results are
    additionally filtered to the caller's own ``tmux_session`` unless
    ``cross_session=True`` is explicitly passed — see
    ``list_siblings_by_group_prefix``'s own docstring for the full rationale.

    Returns:
        List of ``{id, group, metadata, status}`` dicts for every OTHER
        terminal whose group shares the resolved prefix. ``status`` is a
        live, point-in-time snapshot (tedswinyar, PR #433 review): a handoff
        terminal that has COMPLETED can still delete itself between this
        call returning and a caller's follow-up ``send_message`` to it, so a
        discovered sibling is never a guarantee it's still reachable --
        ``status`` lets a caller skip an obviously-finished sibling
        proactively, but callers should still expect sends to occasionally
        fail against a sibling that disappeared in that window.
    """
    caller_metadata = get_terminal_metadata(caller_id)
    caller_group = caller_metadata.get("group") if caller_metadata else None
    if not caller_group:
        return []
    caller_session = caller_metadata.get("tmux_session") if caller_metadata else None
    max_depth = len(caller_group)
    effective_depth = max_depth if depth is None else depth
    effective_depth = max(1, min(effective_depth, max_depth))
    prefix = caller_group[:effective_depth]
    siblings = list_siblings_by_group_prefix(
        caller_id, prefix, caller_session=caller_session, cross_session=cross_session
    )
    for sibling in siblings:
        sibling["status"] = reported_status(
            sibling["id"], status_monitor.get_status(sibling["id"])
        ).value
    return siblings


def get_working_directory(terminal_id: str) -> Optional[str]:
    """Get the current working directory of a terminal's pane.

    Args:
        terminal_id: The terminal identifier

    Returns:
        Working directory path, or None if pane has no directory

    Raises:
        ValueError: If terminal not found
        Exception: If unable to query working directory
    """
    try:
        metadata = get_terminal_metadata(terminal_id)
        if not metadata:
            raise ValueError(f"Terminal '{terminal_id}' not found")

        working_dir = get_backend().get_pane_working_directory(
            metadata["tmux_session"], metadata["tmux_window"]
        )
        return working_dir

    except Exception as e:
        logger.error(f"Failed to get working directory for terminal {terminal_id}: {e}")
        raise


def send_input(
    terminal_id: str,
    message: str,
    registry: PluginRegistry | None = None,
    sender_id: str | None = None,
    orchestration_type: OrchestrationType | None = None,
    redelivery: bool = False,
    *,
    is_task: bool = False,
    allow_failed_turn: bool = False,
    frozen_memory: str | None = None,
) -> bool:
    """Send input to terminal via tmux paste buffer.

    Thin wrapper over :func:`dispatch_input` that keeps the ``bool`` contract.
    The contract is load-bearing, not ceremony: ``POST /terminals/{id}/input``
    returns this value on the wire as ``{"success": ...}``, so returning the
    dispatch boundary here would change the API response -- and a first-ever
    dispatch, whose boundary is 0, would read as ``"success": 0``. A caller that
    must later prove the terminal produced output FOR THIS SEND (the deferred
    initial-message path) calls ``dispatch_input`` directly and keeps the
    boundary it returns. ``allow_failed_turn`` is described there too.
    """
    dispatch_input(
        terminal_id,
        message,
        registry=registry,
        sender_id=sender_id,
        orchestration_type=orchestration_type,
        redelivery=redelivery,
        is_task=is_task,
        frozen_memory=frozen_memory,
        allow_failed_turn=allow_failed_turn,
    )
    return True


def _pane_back_at_shell(provider: Any, metadata: Dict[str, Any]) -> Optional[str]:
    """Return the shell's name when the pane's foreground process is the pre-launch shell again.

    The baseline is the provider's ``shell_baseline`` (captured by its
    ``initialize()`` before it launched the CLI) or, for a provider rebuilt after
    a cao-server restart, the ``shell_command`` persisted with the terminal.
    With neither there is nothing to compare against and the answer is None:
    providers that do not record a baseline keep the status-only guard. A
    failed lookup is also None -- it is not evidence of an exit, and the
    status guard still applies -- but it is logged, because silently skipping a
    safety check is how #1018 happened in the first place. Special keys have no
    status guard to fall back on (see ``send_special_key``).
    """
    baseline = getattr(provider, "shell_baseline", None) if provider is not None else None
    if not isinstance(baseline, str) or not baseline:
        baseline = metadata.get("shell_command")
    if not isinstance(baseline, str) or not baseline:
        return None
    try:
        current = get_backend().get_pane_current_command(
            metadata["tmux_session"], metadata["tmux_window"]
        )
    except Exception as exc:  # noqa: BLE001 - a failed probe must not block delivery
        logger.warning(
            "Could not read the pane's foreground process before delivering input (%r); "
            "skipping the bare-shell check",
            exc,
        )
        return None
    if isinstance(current, str) and current == baseline:
        return baseline
    return None


def _runs_after_failed_turn(provider: Any, metadata: Dict[str, Any]) -> bool:
    """Return True only when an ERROR is a failed turn of a CLI that still runs (#2132).

    Needs both the provider's word that the ERROR is the agent's own turn report
    (``error_is_failed_turn``) and a foreground process that is one of the
    provider's ``foreground_commands`` and not the pre-launch shell. Fails
    closed: a lookup that raises, or returns nothing or any other name, is
    False, and the caller refuses as for every other ERROR (#1018).
    """
    if getattr(provider, "error_is_failed_turn", False) is not True:
        return False
    return _cli_in_foreground(provider, metadata)


def _cli_in_foreground(provider: Any, metadata: Dict[str, Any]) -> bool:
    """Return True only when the pane's foreground process is exactly the provider's CLI."""
    try:
        current = get_backend().get_pane_current_command(
            metadata["tmux_session"], metadata["tmux_window"]
        )
    except Exception as exc:  # noqa: BLE001 - no answer is not proof that the CLI runs
        logger.warning(
            "Could not read the pane's foreground process after a failed turn (%r); "
            "refusing input",
            exc,
        )
        return False
    shells = (provider.shell_baseline, metadata.get("shell_command"))
    if current in provider.foreground_commands and current not in shells:
        return True
    logger.info(
        "Refusing input after a failed turn: the pane's foreground process is %r, not one of %s",
        current,
        sorted(provider.foreground_commands),
    )
    return False


def _refuse_if_provider_gone(
    terminal_id: str,
    provider: Any,
    metadata: Dict[str, Any],
    allow_failed_turn: bool = False,
    passed_error: bool = False,
) -> bool:
    """Raise ``TerminalInputBlockedError`` unless the terminal can safely receive typed input.

    Called immediately before the keystroke is sent (#1018). Two independent
    checks, either of which refuses:

    1. The monitor's current status is ERROR -- the same guard that already ran
       at the top of ``dispatch_input``, re-read now because the first read is
       stale by the time we type (the reporter measured 150 ms between readiness
       and ERROR, and 700 ms more before the send). With ``allow_failed_turn``,
       an ERROR that ``_runs_after_failed_turn`` accepts does not refuse. The
       pane's foreground process must then be the CLI itself, also when the status
       left ERROR after the first guard let the send through (``passed_error``).
    2. The pane's foreground process is the shell that was running before the
       CLI launched. This does not consult the provider's own ``get_status`` or
       its ``_initialized`` flag, so it holds during startup, after a restart,
       and for every provider that records a baseline, whatever its frame parser
       made of the pane.

    Returns True when it let an ERROR through, else False.
    """
    failed_turn = status_monitor.get_status(terminal_id) == TerminalStatus.ERROR
    if failed_turn:
        if not (allow_failed_turn is True and _runs_after_failed_turn(provider, metadata)):
            raise ProviderExitedInputBlockedError(
                f"Terminal {terminal_id} provider is in ERROR state "
                "(provider process may have exited). Refusing to deliver input."
            )
    elif passed_error and not _cli_in_foreground(provider, metadata):
        raise ProviderExitedInputBlockedError(
            f"Terminal {terminal_id} left ERROR, but its foreground process could not be "
            "confirmed as the provider's CLI. Refusing to deliver input."
        )
    if failed_turn or passed_error:
        # The CLI's own name was just read; another read could only accept more names.
        return failed_turn
    _refuse_if_pane_back_at_shell(terminal_id, provider, metadata)
    return False


def _refuse_if_pane_back_at_shell(
    terminal_id: str, provider: Any, metadata: Dict[str, Any]
) -> None:
    """Raise ``ProviderExitedInputBlockedError`` when the pane is the pre-launch shell again.

    Check 2 of ``_refuse_if_provider_gone``, on its own for ``send_special_key``,
    which does not refuse on status ERROR (#2166).
    """
    shell = _pane_back_at_shell(provider, metadata)
    if shell is not None:
        logger.error(
            "Terminal %s: the pane's foreground process is the shell (%s) that was running "
            "before the provider launched; the provider has exited. Refusing to deliver input.",
            terminal_id,
            shell,
        )
        raise ProviderExitedInputBlockedError(
            f"Terminal {terminal_id} is a bare shell ({shell}): the provider process has "
            "exited and typed input would be executed as commands. Refusing to deliver input."
        )


def history_unavailable(terminal_id: str, wanted: bool = False) -> bool:
    """Whether CAO can only read this terminal's screen for now, and types nothing into it."""
    # Tolerates test doubles that stand in for a backend, as ``_backend_read_cap`` does.
    ask = getattr(get_backend(), "history_unavailable", lambda *_args: False)
    return ask(terminal_id, wanted) is True


def history_notice(terminal_id: str) -> Dict[str, str]:
    """``history_unavailable`` in plain words, as a field of an API answer; else empty."""
    try:
        if history_unavailable(terminal_id):
            return {"history_unavailable": f"{HISTORY_UNAVAILABLE}, so messages wait"}
    except Exception as exc:  # noqa: BLE001 - a notice must never fail a status read
        logger.debug("history notice of %s: %s", terminal_id, exc)
    return {}


class TerminalRowMissingError(InputNotSentError, ValueError):
    """``dispatch_input`` found no metadata row, or a step before the send raised ``ValueError``.

    Nothing was typed, and a later attempt cannot get past the same rejection,
    so the inbox fails such a message at once (reply-delivery-failure F5). It
    is also a ``ValueError``, so POST /terminals/{id}/input still answers 404,
    as it did before the send was classified.
    """


class DispatchBoundarySamples:
    """Both output-generation samples one ``dispatch_input`` call takes.

    ``dispatch_input`` returns the later sample. A caller that also needs the
    earlier one passes an instance and reads it afterwards.

    - ``before_preparation``: armed, buffer cleared, before the provider
      bookkeeping and the backend's own preparation. This was the boundary
      before #709.
    - ``before_write``: taken from the backend's ``pre_write_hook``, at the last
      point before the pane write. ``None`` when the backend never called the
      hook or the sample failed, in which case the earlier one was returned.

    ``bare_enter_sent`` is set by a redelivery that only pressed Enter on the
    text already in the composer, which takes neither sample.

    A status stamped above the first and not above the second was earned from
    output that landed between them: old output, not evidence of this send. The
    first-task confirmation uses that to tell this case from "no output at all"
    (see ``_confirm_worker_started_or_resubmit``).
    """

    __slots__ = ("before_preparation", "before_write", "bare_enter_sent")

    def __init__(self) -> None:
        self.before_preparation: Optional[int] = None
        self.before_write: Optional[int] = None
        self.bare_enter_sent = False

    def earlier_if_resampled(self) -> Optional[int]:
        """The earlier sample, but only when a later one was taken at the pane write."""
        return self.before_preparation if self.before_write is not None else None


def _mark_dispatched(
    provider: BaseProvider, redelivery: bool, after_failed_turn: bool = False
) -> None:
    """Tell ``provider`` that CAO sends it input.

    :param provider: The terminal's provider.
    :param redelivery: The input re-sends the dispatch that CAO still waits on, so it starts
        no new logical turn.
    :param after_failed_turn: The guard let the input through after a failed turn.
    """
    if redelivery:
        provider.mark_redelivery_received()
    elif after_failed_turn:
        provider.mark_failed_turn_retry()
    else:
        provider.mark_input_received()


def dispatch_input(
    terminal_id: str,
    message: str,
    registry: PluginRegistry | None = None,
    sender_id: str | None = None,
    orchestration_type: OrchestrationType | None = None,
    redelivery: bool = False,
    frozen_memory: str | None = None,
    boundary_samples: DispatchBoundarySamples | None = None,
    refuse_if_waiting: bool = False,
    typed_text: str | None = None,
    published: Sequence[tuple[str, str]] | None = None,
    *,
    is_task: bool = False,
    allow_failed_turn: bool = False,
) -> int:
    """Send input to terminal via tmux paste buffer and return its dispatch boundary.

    The return value is ``status_monitor.output_generation()`` sampled at the
    dispatch boundary: after the monitor has been armed and the rolling buffer
    cleared, and before any key reaches the pane. Any output generation strictly
    greater than it is output that changed the screen after this send -- the
    evidence ``_wait_for_post_dispatch_start`` needs. (It is counted in the same
    units as the status stamp and the ``output_generation`` that
    ``GET /terminals/{id}`` reports, which is what lets a client compare them.) It
    has to be captured here rather than by the caller after this function returns,
    because ``send_keys`` includes the provider's submit delay, during which a fast
    worker can already emit and complete; sampled afterwards, those chunks would be
    inside the baseline and a genuine completion would read as pre-dispatch.

    The sample is taken again from the backend's ``pre_write_hook``, at the last
    point before the pane write, and that later value is the one returned
    (#709); see the comment at the ``send_keys`` call.
    ``boundary_samples``, when given, receives both samples.

    Uses bracketed paste mode (-p) to bypass TUI hotkey handling. The number
    of Enter keys sent after pasting is determined by the provider's
    ``paste_enter_count`` property (e.g., some TUIs need 2 Enters because
    bracketed paste triggers multi-line mode).

    ``redelivery`` is set only by :func:`redeliver_dropped_message`'s full
    re-send: the very same logical dispatch is being delivered a second time
    because the first attempt never reached the agent, not a new turn. It is
    forwarded as ``mark_redelivery_received()`` so a provider can refresh its
    per-delivery-attempt state without advancing its logical turn count. It is
    declared ahead of ``frozen_memory`` so the memory block stays the final
    parameter.

    ``frozen_memory`` is forwarded UNCHANGED to :func:`inject_memory_context` and
    is otherwise none of this function's business — not inspected, not validated,
    not logged. It is defaulted so existing positional callers (notably
    ``agent_step.run_agent_step``, which passes two positional arguments) are
    unaffected.

    ``typed_text``, when given, is typed instead of ``message``, below any memory
    block. ``message`` stays what the memory lookup and the plugins see. The
    inbox uses it for a late message, which it types with a note in front, and
    for messages typed together. For those, ``published`` lists the (sender,
    stored text) of each, and each gets its own plugin event.

    ``is_task`` is set by callers that send a task without an orchestration type
    (flows, workflow steps, memory tasks): it is never an answer to an open dialog.

    A terminal in ERROR refuses the input. ``allow_failed_turn`` makes one exception:
    the provider reported a failed turn and still runs (``_runs_after_failed_turn``,
    #2132). One caller sets it: ``api.main.send_terminal_input``, for a request with
    ``allow_failed_turn=true`` and neither a sender nor an orchestration type, which
    the web dashboard sends. A send that CAO or an agent makes must not: a task typed
    again after its turn failed would run twice. So it has no effect with an
    orchestration type or ``is_task``, and excludes ``redelivery``.

    Raises:
        TerminalRowMissingError: The terminal has no metadata row, or ``redelivery``
            and ``allow_failed_turn`` are both set. It is both a ``ValueError`` and
            an ``InputNotSentError``.
        TerminalInputBlockedError: The terminal refused input (a prompt, a
            pending identity check, another agent than the one it was started
            with, or a provider that exited).
        TerminalNotFoundError: The backend could not resolve the pane.
        InputNotSentError: Any other failure before the backend's send call,
            so nothing was typed (reply-delivery-failure D4); the original
            exception is its ``__cause__``. A backend may raise it from the
            send call too, when it proves nothing was written. As
            ``HistoryUnavailableError``: the same call works later.
        Exception: Any other failure in or after the send call, when some or
            all of the text may have reached the terminal.
    """
    if orchestration_type is not None or is_task:
        allow_failed_turn = False
    passed_error = False
    # Set just before the backend's send call: a failure before it typed nothing.
    sending = False
    exiting = False
    memory_added, briefing = False, ""
    try:
        if redelivery and allow_failed_turn:
            raise ValueError("A redelivery cannot be allowed after a failed turn")
        metadata = get_terminal_metadata(terminal_id)
        if not metadata:
            raise TerminalRowMissingError(f"Terminal '{terminal_id}' not found")

        # A Kiro terminal is typed into only once its row records that its
        # identity check passed (#1074). Until then the pane may be kiro-cli's
        # kiro_default fallback, with every built-in tool and trust-all-tools
        # accepted, sitting at a perfectly ordinary IDLE. This reads the durable
        # row, not the monitor's in-memory status. See terminal_input_refusal.
        refusal = terminal_input_refusal(terminal_id, metadata)
        if refusal is not None:
            raise refusal
        # Before the first effect (the one-time memory block). The backend checks again.
        if history_unavailable(terminal_id, wanted=True):
            raise HistoryUnavailableError()

        provider = provider_manager.get_provider(terminal_id)
        orchestration_value = _orchestration_value(orchestration_type)

        if provider or refuse_if_waiting:
            current_status = status_monitor.get_status(terminal_id)

            if refuse_if_waiting and current_status == TerminalStatus.WAITING_USER_ANSWER:
                raise TerminalInputBlockedError(
                    f"Terminal {terminal_id} is waiting for a user answer.",
                    reason=TerminalInputBlockedReason.WAITING_USER_ANSWER,
                )

            # Guard: refuse to type into a terminal whose provider process has
            # exited. Without this check, queued messages would be pasted into
            # a bare shell and executed as arbitrary commands. The subclass
            # tells the deferred-init path this is a dead worker to tear down,
            # not a prompt to leave for the operator (#1018 review).
            if current_status == TerminalStatus.ERROR:
                passed_error = allow_failed_turn is True and _runs_after_failed_turn(
                    provider, metadata
                )
                if not passed_error:
                    raise ProviderExitedInputBlockedError(
                        f"Terminal {terminal_id} provider is in ERROR state "
                        "(provider process may have exited). Refusing to deliver input.",
                        reason=TerminalInputBlockedReason.PROVIDER_ERROR,
                    )

            # Any orchestration type is machine-originated input (#896): an inbox
            # delivery is just as much so as an assign, and the dialog cannot
            # tell them apart -- it ate the paste and the trailing Enter answered
            # the question. Only a real answer_user_prompt call or the operator
            # typing by hand (no orchestration type, so an empty value here) may
            # resolve a prompt. Shared with the bare-Enter recovery's own check;
            # see ``_dialog_blocks_orchestrated_input``.
            #
            # The second test covers a status that is wrong (#896 case 2): on a
            # backend with native status it reads the pane, once, and refuses
            # the same way. It runs whatever that status says, because herdr's
            # ``done`` reaches here as PROCESSING during the flush wait. It sits
            # before inject_memory_context so a refusal, which the inbox retries,
            # does not spend the terminal's one-time memory block.
            #
            # Both refusals are the same exception type and reason, which is what
            # callers branch on. The message says which of the two it was. A
            # pane-check refusal that repeats one already logged says so on the
            # exception, and is then logged at DEBUG here and by the inbox.
            #
            # The two name different remedies. answer_user_prompt acts only on
            # a terminal whose REPORTED status is waiting_user_answer, so it
            # can clear a status-guard refusal and refuses a pane-check one,
            # where the status is by definition something else. That refusal
            # says so and names the remedy that works: answer in the terminal.
            blocked_by_status = _dialog_blocks_orchestrated_input(
                provider, orchestration_type, current_status
            )
            pane_check = (
                _NO_PANE_HOLD
                if blocked_by_status
                else _check_pane_for_unreported_dialog(
                    terminal_id,
                    provider,
                    orchestration_type,
                    metadata,
                    # The inbox puts a refused message back to PENDING and tries it
                    # again. The re-send of a message it already typed is not retried.
                    # A direct POST /terminals/{id}/input of this type looks the same
                    # here, so its refusal leaves a hold that expires.
                    retried=orchestration_value == OrchestrationType.SEND_MESSAGE.value
                    and not redelivery,
                )
            )
            if blocked_by_status:
                raise TerminalInputBlockedError(
                    f"Terminal {terminal_id} is waiting for a user answer. "
                    "Use answer_user_prompt to submit a selection or approval before "
                    f"sending {orchestration_value} input.",
                    reason=TerminalInputBlockedReason.WAITING_USER_ANSWER,
                )
            if pane_check.held:
                reported = getattr(current_status, "value", current_status)
                on_screen = (
                    "a dialog was open on the last screen CAO could read, and it cannot "
                    "read the pane now"
                    if pane_check.unreadable
                    else "a dialog is open on screen"
                )
                raise TerminalInputBlockedError(
                    f"Terminal {terminal_id} is waiting for a user answer: its reported "
                    f"status was {reported}, but {on_screen} "
                    "(native-status pane check). Answer the dialog in the terminal "
                    f"itself before sending {orchestration_value} input. "
                    f"{_PANE_CHECK_ANSWER_USER_PROMPT_NOTE}",
                    reason=TerminalInputBlockedReason.WAITING_USER_ANSWER,
                    repeat_of_logged_hold=pane_check.repeat,
                    dialog_unreported_by_status=True,
                )

            # The agent can have changed since the start (#1135). Before the memory
            # step, so that a refusal does not spend the one-time memory block. An
            # answer to an open dialog is not refused because the dialog hides the
            # header, and only a direct exit command skips the check. An inbox message
            # does not wait here: it stays queued and is tried again.
            direct = not (orchestration_value or is_task or redelivery)
            exiting = direct and provider is not None and message == provider.exit_cli()
            if not exiting:
                _refuse_if_agent_changed(
                    terminal_id,
                    provider,
                    metadata,
                    wait=orchestration_value != OrchestrationType.SEND_MESSAGE.value,
                    hidden_ok=direct and current_status == TerminalStatus.WAITING_USER_ANSWER,
                )

        # Inject memory context into the very first user message after init.
        # Phase 1 wires injection inline for every provider. The Kiro
        # AgentSpawn hook will replace this path once the plugin
        # migration PR lands; until then, inline injection is the only
        # delivery path.
        # Keep the original message for the PostSendMessageEvent so
        # plugins/webhooks see what the caller sent — not the
        # internal <cao-memory> block that we paste into the TUI.
        original_message = message
        # A direct exit command goes out as it is, with no memory block.
        if not exiting:
            briefing = memory_briefing.peek_briefing_block(terminal_id)
            message = inject_memory_context(message, terminal_id, frozen_memory)
            memory_added = message != original_message
        if typed_text is not None:
            # The injection only prepends, so what it added is all but the message.
            message = message[: len(message) - len(original_message)] + typed_text

        # THE LAST CHECK BEFORE TYPING (#1018). The status read above is now
        # one memory-service call old, and it was only ever the monitor's
        # cached verdict: in the reporter's log the monitor flipped the
        # terminal to ERROR 154 ms after initialize() finished and the task was
        # typed 700 ms after that regardless. Re-read the status, and --
        # independently of any status and of whether the provider finished
        # initializing -- compare the pane's foreground process with the shell
        # that was running before the CLI launched. A pane whose foreground
        # process is that shell again is a bare shell, and bash executes every
        # line pasted into it.
        #
        # What remains between here and send_keys: the monitor arm, the buffer
        # clear, the provider's dispatch bookkeeping -- which for codex
        # includes one pane capture in record_dispatched_message() -- and then
        # the paste itself. That is a check-then-act window of one tmux
        # round trip, far shorter than before but not zero; a CLI that exits
        # after the paste and before Enter can still hand the pasted bytes to
        # its shell, and a design that types input cannot close that. Placed
        # after inject_memory_context() deliberately, because the memory
        # lookup is the slow step; the cost is that a refused send has
        # consumed the terminal's one-time memory block (#1018 review, P3-3).
        # A refusal here raises before any of that bookkeeping runs.
        after_failed_turn = _refuse_if_provider_gone(
            terminal_id, provider, metadata, allow_failed_turn, passed_error
        )

        # Check how many Enter keys the provider needs after paste
        enter_count = provider.paste_enter_count if provider else 1

        # Arm the StatusMonitor stickiness gate so that the next provider-
        # detected PROCESSING transition is honored (overriding the latched
        # IDLE/COMPLETED). Without this, sticky ready-status would block
        # the genuine PROCESSING signal that arrives once the agent starts
        # working on the new message.
        #
        # A provider that assumes PROCESSING on dispatch is marked first: a poll right after
        # notify_input_sent re-checks that PROCESSING with the provider, which must already
        # wait for this message's turn, not read the last turn's answer as COMPLETED.
        # After a failed turn every provider is handled so: a caller that waits for this
        # message would take the last turn's ERROR, still cached, as its failure (#2132).
        mark_first = False
        if provider is not None and (
            provider.assume_processing_on_dispatch is True or after_failed_turn is True
        ):
            mark_first = True
            _mark_dispatched(provider, redelivery, after_failed_turn is True)
            status_monitor.notify_input_sent(terminal_id, assume_processing=True)
        else:
            status_monitor.notify_input_sent(terminal_id)

        # Clear ONLY the rolling byte buffer BEFORE sending keys, so stale idle
        # prompts from BEFORE the input can't trigger a false COMPLETED
        # (kiro-cli 2.11's TUI keeps the "ask a question" placeholder in the raw
        # buffer, which combined with input_received=True would return COMPLETED
        # within seconds of send_input). Clearing here — not after send_keys —
        # avoids a race: send_keys includes a submit-delay sleep during which
        # the agent can begin emitting output; a post-send_keys clear would wipe
        # that newly-emitted first chunk of the turn (lost from
        # GET /terminals/{id}/output?mode=full and from early detection). This
        # uses clear_rolling_buffer (byte-only), which preserves the sticky-latch
        # arm set by notify_input_sent above; reset_buffer would wipe the arm and
        # latch-block the IDLE→PROCESSING transition for the whole turn.
        # Give stateful providers the same explicit generation boundary as the
        # rolling byte buffer.  Grok uses this to distinguish a new,
        # byte-identical completion from a retained completion screen.
        status_monitor.clear_rolling_buffer(terminal_id, provider)

        # THE DISPATCH BOUNDARY. Sampled here -- armed, buffer cleared, no key
        # sent yet -- and returned to the caller. Output that lands from this
        # point on is output produced after this send; output that landed before
        # it is already inside the value and can never count as evidence. It
        # must not be taken any later in THIS function: one line later send_keys
        # starts, and its submit delay is exactly the window in which a fast
        # worker emits and completes (reviewer-reproduced on PR #566). The
        # backend re-takes it from inside send_keys, just before the pane write
        # (see ``_resample_dispatch_boundary`` below); this sample is what is
        # returned when a backend never gets that far or never calls the hook.
        #
        # Deliberately a separate lock acquisition AFTER the clear, not atomic
        # with it. A chunk that lands between the two is pre-dispatch output (no
        # key has been sent), and this ordering folds it INTO the baseline, so it
        # cannot pass for evidence. Sampling under the clear's own lock would
        # leave that chunk outside the baseline and count it -- the false
        # confirmation this gate exists to prevent.
        dispatch_boundary = status_monitor.output_generation(terminal_id)
        if boundary_samples is not None:
            boundary_samples.before_preparation = dispatch_boundary

        # Mark the provider before send_keys rather than after it.  send_keys
        # includes the provider-specific submit delay, during which a fast CLI
        # can already emit its first processing and completion frames.  Those
        # frames must be parsed as belonging to this turn, not as a stale
        # post-clear redraw.  StatusMonitor has already armed and cleared the
        # same dispatch boundary above.
        #
        # A redelivery re-sends the dispatch CAO is still waiting on, so it gets
        # the same boundary but must not be counted as a new logical turn.
        # (A provider that assumes PROCESSING on dispatch was marked above.)
        if provider:
            if not mark_first:
                _mark_dispatched(provider, redelivery)
            provider.record_dispatched_message(message)

        def _resample_dispatch_boundary() -> None:
            # The provider bookkeeping above and the backend's own preparation
            # (on tmux a cancel, a foreground-command probe and load-buffer,
            # each a subprocess) all run after the sample above and before any
            # key reaches the pane. A receiver that is still emitting while it
            # reads as ready advances the generation in that window, and a
            # status earned from that old output then sat above the boundary
            # and confirmed a send whose Enter was swallowed, so the recovery
            # was skipped (#709). The backend calls this at its last point
            # before the write, which folds that output into the baseline for
            # the same reason the sample above follows the clear.
            #
            # Never raises: the backend calls it between its preparation and
            # the write, and a failed sample must cost only the later boundary,
            # not the send. The earlier sample then stands.
            nonlocal dispatch_boundary
            try:
                dispatch_boundary = status_monitor.output_generation(terminal_id)
                if boundary_samples is not None:
                    boundary_samples.before_write = dispatch_boundary
            except Exception as exc:  # noqa: BLE001 - see above
                logger.warning(
                    "Could not re-sample the dispatch boundary for %s before the pane "
                    "write (%r); keeping the earlier sample",
                    terminal_id,
                    exc,
                )

        backend = get_backend()
        submit_delay = provider.paste_submit_delay if provider else 0.3
        sending = True
        backend.send_keys(
            metadata["tmux_session"],
            metadata["tmux_window"],
            message,
            enter_count=enter_count,
            force_bracketed_paste=True,
            submit_delay=submit_delay,
            pre_write_hook=_resample_dispatch_boundary,
        )

        update_last_active(terminal_id)
        logger.info(f"Sent input to terminal: {terminal_id}")
        if registry is not None and sender_id is not None and orchestration_type is not None:
            # Telemetry (opt-in; no-ops without the [otel] extra or when the SDK
            # is disabled): record a GenAI ``execute_tool`` span for the dispatch,
            # count it, and propagate the active trace context into the plugin
            # event so downstream consumers can continue the trace.
            from cli_agent_orchestrator.telemetry import (
                execute_tool_span,
                inject_traceparent,
                record_orchestration_dispatch,
            )

            with execute_tool_span(
                f"send_message:{orchestration_value}",
                conversation_id=metadata["tmux_session"],
            ):
                record_orchestration_dispatch(orchestration_value)
                for event_sender, event_text in published or [(sender_id, original_message)]:
                    dispatch_plugin_event(
                        registry,
                        "post_send_message",
                        PostSendMessageEvent(
                            session_id=metadata["tmux_session"],
                            sender=event_sender,
                            receiver=terminal_id,
                            message=event_text,
                            orchestration_type=orchestration_type,
                            traceparent=inject_traceparent(),
                        ),
                    )
        return dispatch_boundary

    except Exception as e:
        if memory_added and isinstance(e, HistoryUnavailableError):
            # Nothing was typed, so the next try brings the one-time memory block again.
            memory_briefing.put_back_briefing_block(terminal_id, briefing)
            with _memory_injected_lock:
                _memory_injected_terminals.discard(terminal_id)
        # ERROR, except for a pane-check hold whose episode was already logged
        # at ERROR once (#896): the inbox retries it for as long as the dialog
        # stays open.
        logger.log(
            (
                logging.DEBUG
                if isinstance(e, TerminalInputBlockedError) and e.repeat_of_logged_hold
                else logging.ERROR
            ),
            f"Failed to send input to terminal {terminal_id}: {e}",
        )
        # Nothing reached the pane before send_keys (reply-delivery-failure D4).
        # Refusals and an unresolved pane keep their own types: their callers
        # branch on them. A missing row is already an InputNotSentError. A
        # ValueError stays one (POST /terminals/{id}/input maps it to 404).
        if not sending and not isinstance(
            e, (TerminalInputBlockedError, TerminalNotFoundError, InputNotSentError)
        ):
            if isinstance(e, ValueError):
                # The text is the 404's detail: keep what the ValueError said.
                raise TerminalRowMissingError(str(e)) from e
            raise InputNotSentError(f"{type(e).__name__}: {e}") from e
        raise


def send_special_key(terminal_id: str, key: str) -> bool:
    """Send a tmux special key sequence (e.g., C-d, C-c) to terminal.

    Unlike send_input(), this sends the key as a tmux key name (not literal text)
    and does not append a carriage return. Used for control signals like Ctrl+D (EOF).

    Args:
        terminal_id: Target terminal identifier
        key: Tmux key name (e.g., "C-d", "C-c", "Escape")

    Returns:
        True if the key was sent successfully

    Raises:
        ValueError: If terminal not found
        ProviderExitedInputBlockedError: If the pane is back at the shell that
            was running before the provider launched
    """
    try:
        metadata = get_terminal_metadata(terminal_id)
        if not metadata:
            raise ValueError(f"Terminal '{terminal_id}' not found")

        # The same gate as dispatch_input (#1074): a special key is still typed
        # input (``/key`` accepts single characters, Space and Enter), and
        # ``/key``, MCP answer_user_prompt and the AG-UI path all reach here.
        refusal = terminal_input_refusal(terminal_id, metadata)
        if refusal is not None:
            raise refusal

        # A key can run what is on a bare shell's line (#2166). Unlike in
        # dispatch_input, status ERROR does not refuse: a live CLI can read ERROR
        # after a swallowed Enter, and still needs the recovery Enter and C-c.
        try:
            provider = provider_manager.get_provider(terminal_id)
        except Exception:
            provider = None
        _refuse_if_pane_back_at_shell(terminal_id, provider, metadata)

        # Arm StatusMonitor stickiness: special keys (Enter on a permission
        # prompt, C-c interrupting work, C-d sending EOF) all initiate a new
        # processing cycle that must be allowed to push past any latched
        # ready status.
        status_monitor.notify_input_sent(terminal_id)
        get_backend().send_special_key(metadata["tmux_session"], metadata["tmux_window"], key)

        update_last_active(terminal_id)
        logger.info(f"Sent special key '{key}' to terminal: {terminal_id}")
        return True

    except Exception as e:
        logger.error(f"Failed to send special key to terminal {terminal_id}: {e}")
        raise


def exit_terminal_cli(terminal_id: str) -> None:
    """Send the provider-specific exit command to gracefully shut down the CLI.

    Mirrors the ``POST /terminals/{id}/exit`` endpoint: resolve the provider,
    send ``provider.exit_cli()`` — as a tmux key sequence when it is one (e.g.
    ``C-d``), else as literal input (e.g. ``/exit``). This is the graceful CLI
    shutdown that should precede ``delete_terminal`` (which goes straight to
    ``kill_window``). Both the endpoint and ``run_agent_step`` call this so the
    exit-then-delete lifecycle is implemented once.

    Raises:
        ValueError: if no provider is registered for ``terminal_id``.
    """
    provider = provider_manager.get_provider(terminal_id)
    if provider is None:
        raise ValueError(f"Provider not found for terminal {terminal_id}")
    exit_command = provider.exit_cli()
    # Some providers use tmux key sequences (e.g., "C-d" for Ctrl+D) instead of
    # text commands (e.g., "/exit"). Key sequences must be sent via
    # send_special_key() to be interpreted by tmux, not as literal text.
    if exit_command.startswith(("C-", "M-")):
        send_special_key(terminal_id, exit_command)
    else:
        send_input(terminal_id, exit_command)


def get_output_context(terminal_id: str) -> Optional[str]:
    """Return raw terminal output for provider-owned error classification.

    This is deliberately separate from :func:`get_output`: that function returns
    extracted assistant text, where a legitimate answer and provider chrome can be
    byte-identical.  The raw capture carries the adapter's response-marker context,
    so the classifier can distinguish ownership instead of guessing from words.

    Best-effort by design.  A missing terminal, backend, or buffer means there is
    no positive ownership evidence; callers must treat ``None`` as "do not classify"
    rather than as a step failure.
    """
    try:
        metadata = get_terminal_metadata(terminal_id)
        if not metadata:
            return None
        output = status_monitor.get_buffer(terminal_id)
        if output:
            return output
        return get_backend().get_history(metadata["tmux_session"], metadata["tmux_window"])
    except Exception as exc:  # noqa: BLE001 — classifier context is best-effort
        logger.debug("get_output_context: %s unavailable: %s", terminal_id, exc)
        return None


def get_rendered_output_context(terminal_id: str) -> Optional[str]:
    """Return a rendered pane read for classifying provider-owned errors.

    :func:`get_output_context` prefers the raw buffer, where cursor moves stand
    in for a row's indent. Families told apart by their column
    (``needs_rendered_context``) are judged on the rendered history instead.
    Best-effort: ``None`` means don't classify.
    """
    try:
        metadata = get_terminal_metadata(terminal_id)
        if not metadata:
            return None
        return get_backend().get_history(metadata["tmux_session"], metadata["tmux_window"])
    except Exception as exc:  # noqa: BLE001 — classifier context is best-effort
        logger.debug("get_rendered_output_context: %s unavailable: %s", terminal_id, exc)
        return None


def _backend_read_cap(backend: Any) -> Optional[int]:
    """How many lines one ``get_history`` call can return on ``backend``, or ``None``.

    Read from ``TerminalBackend.max_history_lines`` (#728). ``None`` means the
    backend did not declare a usable ceiling, and ``get_output`` then climbs the
    whole ladder as before. That tolerance exists for the test doubles that
    stand in for a backend; the shipped backends all declare one, and
    ``test/backends/test_history_read_cap.py`` enumerates them so a new one
    cannot ship without it.
    """
    cap = getattr(backend, "max_history_lines", None)
    if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
        return None
    return cap


def screen_only_output(terminal_id: str) -> str:
    """The screen under a line that says so, for a person who looks while there is no history."""
    metadata = get_terminal_metadata(terminal_id)
    if not metadata:
        raise ValueError(f"Terminal '{terminal_id}' not found")
    screen = get_backend().get_history(
        metadata["tmux_session"], metadata["tmux_window"], visible_only=True
    )
    return f"[{HISTORY_UNAVAILABLE}. This is only its screen]\n{screen}"


def get_output(terminal_id: str, mode: OutputMode = OutputMode.FULL) -> str:
    """Get terminal output.

    ``FULL`` mode returns the StatusMonitor rolling buffer (the streamed output
    accumulated from the FIFO pipeline), which is bounded to the most recent
    ``state_buffer_max`` bytes (server setting, see settings_service.py; 32KB
    default); it falls back to a tmux history capture only when that buffer
    is empty. This is a deliberate trade-off in the
    event-driven architecture (instant, no tmux call) — it is *not* unbounded
    scrollback, so very long sessions are truncated to the tail. Use the
    on-disk ``{id}.log`` (LogWriter) or the delete-time ``{id}.scrollback``
    snapshot when complete history is required.

    For ``LAST`` mode, if the provider declares ``extraction_retries > 0``,
    retries extraction with 10 s delays between attempts.  This handles
    TUI-based providers (e.g. Antigravity CLI's renderer) whose notification
    spinners can temporarily obscure response text in the tmux capture buffer.

    If the provider exposes an ``extraction_tail_lines`` attribute, that
    fixed value is used for the history capture and the escalating-fetch
    logic below is skipped.

    Otherwise, extraction uses an escalating fetch strategy: start with a
    small capture window and widen until the response marker is found.
    Steps: 200 -> 500 -> 1000 -> 5000, clipped to the backend's own read
    ceiling (``TerminalBackend.max_history_lines``: 50000 on tmux, 1000 on
    herdr), then one full-scrollback read. If no marker is found anywhere, the
    deepest capture is returned with a [PARTIAL RESPONSE] prefix when it fills
    at least 90% of the deepest depth this backend can serve (the marker was
    likely pushed out), or a [NO RESPONSE] prefix when it is sparser than that
    (the agent likely produced no text response).

    While the history can't be read, this raises ``HistoryUnavailableError``: what the screen
    shows is not the agent's answer. A person who looks gets ``screen_only_output`` instead.
    """
    # Escalation steps used when the provider does not declare extraction_tail_lines.
    _ESCALATION_STEPS = [200, 500, 1000, 5000]

    wanted = answer_wanted.set(answer_wanted.get() or mode == OutputMode.LAST)
    try:
        metadata = get_terminal_metadata(terminal_id)
        if not metadata:
            raise ValueError(f"Terminal '{terminal_id}' not found")

        # Get output from StatusMonitor buffer (instant, no tmux call)
        full_output = status_monitor.get_buffer(terminal_id)
        if not full_output:
            # Fallback to backend history only if buffer not available (edge case)
            full_output = get_backend().get_history(
                metadata["tmux_session"], metadata["tmux_window"]
            )

        if mode == OutputMode.FULL:
            return full_output
        elif mode == OutputMode.LAST:
            provider = provider_manager.get_provider(terminal_id)
            if provider is None:
                raise ValueError(f"Provider not found for terminal {terminal_id}")

            # If the provider pins a fixed scrollback depth, honour it and skip
            # escalation — the provider knows what it needs.
            fixed_extract_lines = getattr(provider, "extraction_tail_lines", None)
            if fixed_extract_lines is not None:
                full_output = get_backend().get_history(
                    metadata["tmux_session"],
                    metadata["tmux_window"],
                    tail_lines=fixed_extract_lines,
                )
                retries = provider.extraction_retries
                last_err: Exception | None = None
                for attempt in range(1 + retries):
                    try:
                        if attempt > 0:
                            time.sleep(10.0)
                            full_output = get_backend().get_history(
                                metadata["tmux_session"],
                                metadata["tmux_window"],
                                tail_lines=fixed_extract_lines,
                            )
                        return provider.extract_last_message_from_script(full_output)
                    except OutputExtractionRejected:
                        # A deliberate content refusal — private reasoning, or a
                        # region that held nothing but chrome and echo. Retrying
                        # cannot help, and the raw fallback below would republish
                        # the very content that was refused.
                        raise
                    except ValueError as exc:
                        last_err = exc
                        logger.debug(
                            "Output extraction attempt %d/%d for %s failed: %s",
                            attempt + 1,
                            1 + retries,
                            terminal_id,
                            exc,
                        )
                # Re-raise as the narrower type: the terminal and provider both
                # resolved, so this is a missing response marker, not a bad
                # reference. Keeps the API boundary from reporting it as 404
                # (issue #570).
                raise OutputExtractionError(str(last_err)) from last_err

            # Escalating fetch: try progressively larger capture windows until
            # the response marker is found or we hit the cap.
            last_err = None
            full_output = ""
            # Deepest capture seen across every rung, by line count. The ladder
            # is not guaranteed monotonic by the backend contract: a deepest
            # rung CAN return less than a shallower one (seen on herdr, where
            # the then-flagless full_history read returned 80 lines right
            # after the 5000-line rung returned 604 — #728; HerdrBackend now
            # asks for its ceiling explicitly). The raw fallback below must
            # publish the most content any rung managed to read, not whatever
            # the last rung happened to return.
            best_output = ""
            best_lines = 0

            def _remember(candidate: str) -> None:
                nonlocal best_output, best_lines
                lines = candidate.count("\n") + 1 if candidate else 0
                if lines > best_lines:
                    best_output, best_lines = candidate, lines

            # Clip the ladder to what this backend can return from one read.
            # A rung above the ceiling costs a round trip and hands back the
            # same bytes as the rung below it: herdr clamps every read to
            # 1000 lines, so its 5000-line rung was dead weight (#728).
            read_cap = _backend_read_cap(get_backend())
            if read_cap is None:
                steps = list(_ESCALATION_STEPS)
            else:
                # A ceiling below the shallowest rung: read what there is.
                steps = [s for s in _ESCALATION_STEPS if s <= read_cap] or [read_cap]
            deepest_reachable = steps[-1]

            for step_lines in steps:
                full_output = get_backend().get_history(
                    metadata["tmux_session"],
                    metadata["tmux_window"],
                    tail_lines=step_lines,
                )
                _remember(full_output)
                try:
                    result = provider.extract_last_message_from_script(full_output)
                    if step_lines > steps[0]:
                        logger.debug(
                            "get_output: %s marker found at %d lines",
                            terminal_id,
                            step_lines,
                        )
                    return result
                except OutputExtractionRejected:
                    # Deliberate content refusal: escalate nothing, fall back to
                    # nothing. See the fixed-tail branch above.
                    raise
                except ValueError as exc:
                    last_err = exc
                    logger.debug(
                        "get_output: %s no marker at %d lines, escalating",
                        terminal_id,
                        step_lines,
                    )

            # All tail-based steps failed — try full scrollback before giving up.
            logger.debug(
                "get_output: %s escalation exhausted, trying full_history",
                terminal_id,
            )
            full_output = get_backend().get_history(
                metadata["tmux_session"],
                metadata["tmux_window"],
                full_history=True,
            )
            _remember(full_output)
            try:
                result = provider.extract_last_message_from_script(full_output)
                logger.debug("get_output: %s marker found in full_history", terminal_id)
                return result
            except OutputExtractionRejected:
                # Deliberate content refusal: never degrade to the raw pane.
                raise
            except ValueError:
                pass

            # Some provider panes contain channels that are never publishable
            # as an agent response. Exhausting the capture window only proves
            # extraction failed; it does not make those raw bytes safe.
            if not getattr(provider, "allow_raw_transcript_fallback", True):
                raise OutputExtractionError(
                    f"{provider.__class__.__name__} could not extract a publishable "
                    "response after exhausting capture escalation."
                ) from last_err

            # Full scrollback also failed — distinguish overflow from no response.
            # If the buffer is close to full (>=90% of last escalation cap), the
            # response marker was likely produced but pushed past the scrollback
            # limit (overflow).  If the buffer is mostly empty, the agent never
            # produced a text response (e.g. only tool calls, crash, or timeout).
            # Measured against the DEEPEST capture any rung achieved, not
            # against whatever the final rung returned: on a backend whose last
            # rung reads shallower than an earlier one, counting the final
            # read's lines reports "sparse buffer -> the agent produced no text
            # response" for a worker that in fact produced thousands of lines
            # (#728). A supervisor reads that label as a worker failure and
            # re-delegates the whole task.
            # And against the deepest depth THIS backend can serve, not the
            # ladder's nominal top: with the threshold fixed at 90% of 5000, a
            # herdr pane that overflowed its entire 1000-line readable depth
            # could never be labelled an overflow (#728).
            full_output = best_output
            actual_lines = best_lines
            overflow_threshold = int(deepest_reachable * 0.9)
            if actual_lines >= overflow_threshold:
                logger.warning(
                    "get_output: %s response marker not found, buffer near-full "
                    "(%d lines >= %d threshold) — likely overflow",
                    terminal_id,
                    actual_lines,
                    overflow_threshold,
                )
                return (
                    f"{_PARTIAL_RESPONSE} - response marker not found, buffer overflow likely "
                    f"({actual_lines} lines retrieved)]\n{full_output}"
                )
            else:
                logger.warning(
                    "get_output: %s response marker not found, buffer sparse "
                    "(%d lines < %d threshold) — agent likely produced no text response",
                    terminal_id,
                    actual_lines,
                    overflow_threshold,
                )
                return (
                    f"{_NO_RESPONSE} - agent completed without producing a text response "
                    f"({actual_lines} lines in buffer)]\n{full_output}"
                )

    except HistoryUnavailableError:
        raise  # the caller tries again; the backend logged it
    except Exception as e:
        logger.error(f"Failed to get output from terminal {terminal_id}: {e}")
        raise
    finally:
        answer_wanted.reset(wanted)


def read_output_range(terminal_id: str, offset: int, length: int) -> str:
    """Read a byte range from a terminal's append-only on-disk log (U5 / #504).

    This is a SEPARATE read path from ``get_output``: that function returns the
    bounded rolling buffer / tmux tail, whereas this reads an exact byte window
    from ``TERMINAL_LOG_DIR / f"{terminal_id}.log"`` — the append-only,
    monotonic file LogWriter maintains (BR-1). Playback (FR-4.3 / FR-7.3) uses
    the ``terminal_offset_start`` / ``terminal_offset_len`` an event carries to
    fetch exactly the output produced around that event, without copying the
    log into the journal (BR-3).

    Args:
        terminal_id: The terminal whose log to read. Validated against the
            workflow name/id charset before it is joined into the log path, so
            a value containing ``/`` / ``..`` / a NUL can never escape
            ``TERMINAL_LOG_DIR`` (path-traversal defense; reuses
            ``_validate_key_part``).
        offset: Byte offset to seek to. Must be ``>= 0``. An offset at or beyond
            EOF is not an error — the read simply returns the available tail
            (empty string when nothing follows the offset) so playback degrades
            gracefully (BR-4).
        length: Maximum number of bytes to read. Clamped to
            ``TERMINAL_RANGE_MAX_LENGTH`` (BR-2) to bound the read.

    Returns:
        The decoded slice, ``bytes.decode("utf-8", errors="replace")`` so a
        range that starts or ends mid-multibyte-sequence never raises (BR-5,
        matching LogWriter's write encoding). Returns ``""`` for a valid
        terminal whose log does not exist yet (nothing has been logged) — a
        missing log is NOT a playback-breaking error (BR-4).

    Raises:
        ValueError: ``terminal_id`` fails id validation, or ``offset`` is
            negative. Translated to a 400 at the request boundary.
        OSError: A genuine file I/O failure (e.g. a permission error, or the
            path exists but is unreadable). Surfaced to the caller, NOT
            swallowed into an empty string — "nothing logged yet" (return "")
            and "the read failed" (raise) are deliberately distinct outcomes
            (BR-4 / construction error-handling guardrail).
    """
    # Path-traversal defense: reject any id that is not a plain key BEFORE it is
    # joined into the log path. Reuses the workflow key/id validator so the
    # charset rule is defined once (rejects "/", "..", ".", NUL, whitespace).
    _validate_key_part(terminal_id, "terminal_id")

    if offset < 0:
        raise ValueError(f"offset must be >= 0, got {offset}")

    # Clamp the read window (BR-2). A non-positive length reads nothing rather
    # than raising — the route enforces length >= 1, so this is defense in depth.
    capped_length = max(0, min(length, TERMINAL_RANGE_MAX_LENGTH))

    log_path = TERMINAL_LOG_DIR / f"{terminal_id}.log"

    try:
        with open(log_path, "rb") as f:
            f.seek(offset)  # seeking past EOF is legal; the read below yields b""
            data = f.read(capped_length)
    except FileNotFoundError:
        # Valid terminal that has not logged anything yet (or whose log has been
        # cleaned up): an empty range, never an error (BR-4).
        logger.debug(
            "read_output_range: no log file for terminal %s (offset=%d, length=%d) — "
            "returning empty range",
            terminal_id,
            offset,
            capped_length,
        )
        return ""
    except OSError as e:
        # A genuine I/O failure (permission, etc.) is NOT the same as "nothing
        # logged" — surface it rather than masking a real fault as empty output.
        logger.error(
            "read_output_range: I/O error reading log for terminal %s "
            "(offset=%d, length=%d): %s",
            terminal_id,
            offset,
            capped_length,
            e,
        )
        raise

    return data.decode("utf-8", errors="replace")


def capture_terminal_snapshot(terminal_id: str) -> Optional[Dict]:
    """Persist a terminal's scrollback + metadata snapshot. NON-DESTRUCTIVE.

    The read-only first third of terminal teardown, split out so session
    teardown can run it BEFORE the session kill while leaving every destructive
    step until AFTER the kill is confirmed (#498). It has to precede the kill --
    scrollback only exists while the pane does -- and because it only reads tmux
    and writes two files under ``TERMINAL_LOG_DIR``, running it ahead of a kill
    that then fails to confirm changes no terminal state at all.

    Returns the terminal's metadata (both later thirds need it), or None when no
    registry row exists -- i.e. there is nothing to tear down. The returned dict
    carries one key that is NOT a registry column: ``live_working_directory``,
    the pane's cwd read here while the pane still exists.
    ``dismantle_terminal_runtime`` needs it for issue #100's worktree cleanup and
    cannot read it itself -- on the session-teardown path the pane is already
    gone by the time it runs -- so the single read is captured here and passed
    along rather than repeated.
    """
    metadata = get_terminal_metadata(terminal_id)
    if not metadata:
        return None

    # Read the pane's live working directory BEFORE anything destroys the pane.
    # Single read, reused for two purposes: the scrollback snapshot below, and
    # issue #100 Phase 1's worktree cleanup (recognizing a worktree-backed
    # terminal from its live cwd alone -- there is no separate CAO-side record
    # of which terminals are worktree-backed). Best-effort: a read failure
    # means the snapshot's working_directory field is None and no worktree
    # cleanup runs later.
    # Launch-time cwd is durable and is the best fallback once a pane has
    # already disappeared (Herdr pane/workspace close). Prefer a live read when
    # available, but never lose the worktree-cleanup identity solely because
    # the runtime ended before lifecycle reconciliation reached this row.
    live_working_directory = metadata.get("working_directory")
    try:
        observed_cwd = get_backend().get_pane_working_directory(
            metadata["tmux_session"], metadata["tmux_window"]
        )
        if observed_cwd:
            live_working_directory = observed_cwd
    except Exception as e:
        logger.warning(f"Failed to read working directory for {terminal_id}: {e}")
    metadata["live_working_directory"] = live_working_directory

    # Snapshot scrollback + metadata before killing (for debugging/restore)
    try:
        # Capture plain text full scrollback (no -e, no line cap). Rows tmux
        # soft-wrapped at the pane width are rejoined into the lines the program
        # wrote (-J): the workflow transcript route redacts this file, and a
        # pattern matches a secret only whole, so a secret that crossed a wrap
        # must not be split here. `cao terminal restore` then re-wraps the lines
        # at its own pane's width. -J also keeps the trailing spaces a program
        # wrote, which the default capture trims, so they are stripped.
        scrollback = get_backend().get_history(
            metadata["tmux_session"],
            metadata["tmux_window"],
            strip_escapes=True,
            full_history=True,
            join_wrapped=True,
        )
        scrollback = "\n".join(line.rstrip(" ") for line in scrollback.split("\n"))
        # Scrollback is raw terminal history and can hold anything the agent
        # printed, so both sidecars are published 0600 through the atomic
        # writer: a symlink planted at either path is replaced, not followed.
        # The UNLOCKED variant on purpose: every terminal gets its own sidecar
        # names, and the locked writer keeps one lock file per target in
        # LOCK_DIR forever, so it would grow by two files per teardown with
        # nothing to reap them. Unique temp + os.replace is enough here: two
        # concurrent teardowns of the same id cannot tear a file.
        from cli_agent_orchestrator.utils.atomic_file import unlocked_atomic_write

        scrollback_path = TERMINAL_LOG_DIR / f"{terminal_id}.scrollback"
        unlocked_atomic_write(scrollback_path, scrollback, mode=0o600)

        import json as _json

        snapshot = {
            "terminal_id": terminal_id,
            "session_name": metadata["tmux_session"],
            "window_name": metadata["tmux_window"],
            "agent_profile": metadata.get("agent_profile"),
            "provider": metadata["provider"],
            "working_directory": live_working_directory,
            "allowed_tools": metadata.get("allowed_tools"),
            "caller_id": metadata.get("caller_id"),
        }
        snapshot_path = TERMINAL_LOG_DIR / f"{terminal_id}.snapshot.json"
        unlocked_atomic_write(snapshot_path, _json.dumps(snapshot, indent=2), mode=0o600)
    except Exception as e:
        logger.warning(f"Failed to snapshot terminal {terminal_id}: {e}")

    return metadata


def dismantle_terminal_runtime(
    terminal_id: str,
    metadata: Optional[Dict],
    kill_window: bool = True,
) -> bool:
    """Tear down a terminal's runtime state, but NOT its registry row.

    The destructive middle third: herdr inbox deregistration, pipe-pane stop,
    FIFO reader stop, status-monitor clear, the tmux window kill, worktree
    cleanup, provider cleanup, and the per-terminal bookkeeping registries. Every
    step is individually guarded and idempotent, so re-running it on an
    already-dismantled terminal is a no-op -- which is what makes a re-run after
    a failed session teardown safe.

    ``kill_window=False`` skips the two tmux-facing steps (pipe-pane stop and the
    window kill). Session teardown passes False because it has already confirmed
    the whole tmux SESSION gone, so the window no longer exists and both calls
    would only produce spurious warnings.

    For a retained deferred-init tombstone -- ``deferred_init_external_owner``,
    ``deferred_init_failure``, or ``deferred_init_runtime_reclaimed`` -- the two
    label-addressed tmux steps are REPLACED by ``cleanup_terminal_exact``, which
    keys on the terminal id instead. Session and window names are reusable, so a
    tombstone often shares them with a later, unrelated replacement; killing "the
    window called X" would destroy that replacement. ``kill_window=False`` makes
    the exact call identity-proof-only (no mutation), so a caller that already
    established the session is gone still gets a truthful verdict.

    Returns False when the runtime is NOT fully dismantled and the caller must
    keep the registry row for a durable retry. That covers a deferred provider
    cleanup (Grok's private-home owner could not yet be inspected/stopped), a
    FIFO reader that would not stop, and -- for tombstones -- an exact cleanup
    that answered anything other than DELETED or ABSENT (UNKNOWN and
    STILL_PRESENT both mean the runtime may still be live). Reporting True on a
    deferral would turn a temporary process race into a permanent leak, or
    record a still-live runtime as reclaimed.

    An unproven exact result also defers all remaining teardown: in particular,
    a retained failure can be rediscovered after restart while its original
    process still uses its worktree and private provider home. Retaining only
    the registry row cannot undo destruction of those live resources.

    Ordering note: stopping the FIFO reader before killing the window is
    preferred but not load-bearing -- since issue #382 the reader loop uses a
    non-blocking fd plus a ``select`` timeout and holds its own keepalive write
    end, so it can never park waiting on the pane and always observes the stop
    flag within one poll interval.
    """
    runtime_complete = True

    # A retained tombstone outlives its terminal. Before touching anything
    # that is addressed by the terminal's session/window NAME, establish
    # whether the live object at that name is still OURS. Label-addressed
    # teardown stays the historical path for an ordinary live-terminal delete;
    # for a tombstone it is exactly the mistake this contract exists to
    # prevent. (Cross-node/elastic and local paths are otherwise unchanged.)
    tombstone = False
    if metadata and (
        metadata.get("deferred_init_external_owner")
        or metadata.get("deferred_init_failure")
        or metadata.get("deferred_init_runtime_reclaimed")
    ):
        tombstone = True
        try:
            exact = get_backend().cleanup_terminal_exact(
                terminal_id,
                metadata.get("tmux_session"),
                metadata.get("tmux_window"),
                close=kill_window,
            )
        except Exception as e:  # noqa: BLE001 — unproven identity must not read as cleaned
            runtime_complete = False
            logger.warning(
                "Exact cleanup of deferred-init terminal %s raised; retaining its "
                "runtime cleanup for a durable retry: %s",
                terminal_id,
                e,
            )
        else:
            if not exact.reclaimed:
                runtime_complete = False
                logger.warning(
                    "Deferred-init terminal %s was not reclaimed exactly (%s: %s); "
                    "retaining its runtime cleanup for a durable retry",
                    terminal_id,
                    exact.outcome.value,
                    exact.detail,
                )
            else:
                logger.info(
                    "Deferred-init terminal %s exact cleanup: %s (%s)",
                    terminal_id,
                    exact.outcome.value,
                    exact.detail,
                )

        if not runtime_complete:
            return False

    # Unregister from herdr inbox service
    svc = get_herdr_inbox_service()
    if svc:
        try:
            svc.unregister_terminal(terminal_id)
        except Exception as e:
            logger.warning(f"Failed to unregister terminal {terminal_id} from herdr inbox: {e}")

    if metadata and kill_window and not tombstone:
        # Stop pipe-pane logging. Before the FIFO steps below, so the pane stops
        # writing to the FIFO before its reader (and the FIFO file) go away.
        try:
            get_backend().stop_pipe_pane(metadata["tmux_session"], metadata["tmux_window"])
        except Exception as e:
            logger.warning(f"Failed to stop pipe-pane for {terminal_id}: {e}")

    # Deliberately OUTSIDE the `if metadata:` block below: both of these need
    # only terminal_id. Gating them on metadata meant a failed snapshot (a
    # `get_terminal_metadata` that raised, or "database is locked") skipped them,
    # orphaning the FIFO reader thread and the status-detector buffers for a
    # terminal whose row the by-id sweep then deleted anyway -- a reader with
    # nothing left to read from and no record it exists.
    try:
        if fifo_manager.stop_reader(terminal_id) is False:
            runtime_complete = False
    except Exception as e:
        logger.warning(f"Failed to stop FIFO reader for {terminal_id}: {e}")
        runtime_complete = False

    # Clear state detector buffers for this terminal
    try:
        status_monitor.clear_terminal(terminal_id)
    except Exception as e:
        logger.warning(f"Failed to clear state detector for {terminal_id}: {e}")

    if metadata:
        if kill_window and not tombstone:
            # Kill the tmux window (this terminates the agent process)
            try:
                get_backend().kill_window(metadata["tmux_session"], metadata["tmux_window"])
            except Exception as e:
                logger.warning(f"Failed to kill tmux window for {terminal_id}: {e}")

        # issue #100 Phase 1: if this terminal was worktree-backed (its live
        # cwd matched the CAO-managed worktree path shape), remove the
        # worktree + branch now that the process using it is gone.
        # `remove_worktree` is itself best-effort/never-raises, matching
        # every other step in this teardown.
        #
        # The parsed terminal_id MUST match the terminal actually being
        # deleted here, not just "some" CAO worktree path. Without this
        # guard: a worktree-backed terminal A (cwd
        # .../.cao/worktrees/A) can spawn a non-worktree terminal B with
        # working_directory explicitly set to A's cwd (handoff/assign
        # both accept an explicit working_directory, and "here" -- the
        # caller's own directory -- is a common choice). Deleting B --
        # including handoff's automatic success teardown -- would then
        # read B's pane cwd (== A's worktree path), parse terminal_id
        # "A" out of it, and force-remove A's still-running worktree.
        # Mismatched parses now fall through as a no-op leak (Phase 3
        # territory) instead of destroying another terminal's checkout.
        parsed = worktree_service.parse_worktree_path(metadata.get("live_working_directory"))
        if parsed is not None:
            worktree_repo_root, worktree_terminal_id = parsed
            if worktree_terminal_id == terminal_id:
                worktree_service.remove_worktree(
                    worktree_repo_root, worktree_terminal_id, metadata.get("caller_id")
                )

    # Grok cleanup can be deferred when a private-home owner cannot yet be
    # inspected/stopped.  Keep both the provider mapping and DB metadata so
    # a subsequent DELETE can retry; reporting success here would turn a
    # temporary process race into a permanent private-home leak.
    if provider_manager.cleanup_provider(terminal_id) is False:
        return False
    ephemeral_service.release(terminal_id, "terminal_deleted")
    with _memory_injected_lock:
        _memory_injected_terminals.discard(terminal_id)
    with _pane_check_holding_lock:
        _pane_check_holding.pop(terminal_id, None)
    # Drop any per-curator dispatch lock so the registry doesn't grow
    # forever as memory_manager terminals come and go.
    from cli_agent_orchestrator.services.memory_service import _curator_locks

    _curator_locks.pop(terminal_id, None)
    # ``runtime_complete`` aggregates every component above that can report
    # failure, including the exact-identity cleanup for tombstones. The caller
    # (``_retain_deferred_failure_tombstone``) only writes the durable
    # ``deferred_init_runtime_reclaimed`` marker when this is True, so anything
    # short of "exactly DELETED or ABSENT, and every other step succeeded" stays
    # retryable instead of being recorded as reclaimed.
    return runtime_complete


def delete_terminal_row(
    terminal_id: str,
    metadata: Optional[Dict],
    registry: PluginRegistry | None = None,
    *,
    end_reason: str,
) -> bool:
    """Drop a terminal's registry row; emit ``post_kill_terminal`` only when a registry is passed.

    The final third of terminal teardown, split out so session teardown can
    defer it past its kill-confirmation point (#498) -- deleting a row for a
    session that turns out to still be alive is exactly how the registry and
    tmux diverge. ``metadata`` is what ``capture_terminal_snapshot`` returned;
    it is needed for the event payload because the row is gone by the time the
    event is built.

    ``registry=None`` drops the row (and its sidecars, open delegation edges and
    ephemeral binding) WITHOUT emitting ``post_kill_terminal``. Every caller but
    one passes None: session teardown and the single-terminal ``delete_terminal``
    hold the lifecycle lock and emit the event themselves once it is released, so
    that no third-party plugin ever runs inside the critical section; the retention
    sweep (``cleanup_service``) and the stale-row purge for a reused session name
    emit nothing. Only keep's cleanup (``keep_service``) passes its registry
    straight through, and that event is dispatched from here.

    ``end_reason`` (one of ``database.LAUNCH_END_REASONS``) is stamped on the
    terminal's launch record (issue #1082); the caller names why it ended.
    """
    # Serialize row deletion with fallback publication. Otherwise a deferred
    # init task can exhaust DB retries, a concurrent DELETE can remove the row
    # and existing sidecars, and then the background task can publish a new
    # orphan sidecar after DELETE has already returned.
    with _DEFERRED_INIT_SIDECAR_LOCK:
        deleted = db_delete_terminal(terminal_id, end_reason=end_reason)
        # Sidecars are keyed by terminal id and are safe to remove even when the
        # DB row was already deleted by another lifecycle owner.
        _delete_deferred_failure_fallback(terminal_id)
        _delete_deferred_init_complete_fallback(terminal_id)
    # Close every delegation edge still open on this terminal, without a
    # notice. ``delete_terminal`` has already told waiting callers; session
    # teardown, retention cleanup and the stale-row purge come straight here,
    # and an edge they left open would stay armed with no terminal behind it,
    # re-evaluated by every sweep. Runs even when another owner deleted the row.
    try:
        closed = close_open_edges_for_terminal(terminal_id, EdgeState.WORKER_ENDED)
        _refresh_waiting_labels_of(closed)
    except Exception as exc:  # noqa: BLE001 - best-effort; the row is already gone
        logger.warning("Could not close delegation edges of %s: %s", terminal_id, exc)
    if deleted:
        ephemeral_service.release(terminal_id, "terminal_gone")
    logger.info(f"Deleted terminal: {terminal_id}")
    if deleted and metadata and registry is not None:
        _emit_post_kill_terminal(registry, terminal_id, metadata)
    return deleted


def _emit_post_kill_terminal(
    registry: PluginRegistry | None, terminal_id: str, metadata: Dict
) -> None:
    """Dispatch ``post_kill_terminal`` for a terminal whose row is already gone."""
    dispatch_plugin_event(
        registry,
        "post_kill_terminal",
        PostKillTerminalEvent(
            session_id=metadata["tmux_session"],
            terminal_id=terminal_id,
            agent_name=metadata.get("agent_profile"),
        ),
    )


def delete_terminal(
    terminal_id: str, registry: PluginRegistry | None = None, *, end_reason: str
) -> bool:
    """Delete terminal and kill its tmux window.

    Single-terminal teardown: all three thirds back to back, in the order they
    have always run. Session teardown does NOT use this -- it interleaves its own
    tmux kill-confirmation between them (see ``services/session_service.py``).

    Runs under ``session_lifecycle_lock`` for the terminal's session (#1468), as
    ``delete_session`` does. A create commits its row inside that lock and
    registers its FIFO reader and provider before releasing it, so a delete that
    takes the lock waits for those registrations and then tears them down,
    instead of dropping the row while the create is still registering. The row
    is re-read once the lock is held: a session teardown or another delete may
    have removed it while this one waited.

    The lock is not reentrant. A caller that already holds it for this session
    must call ``_delete_terminal_locked`` instead. Synchronous and blocking on a
    ``threading.Lock``: async callers run it through ``asyncio.to_thread``. The one
    caller that still runs it on the event loop is the herdr ``pane.closed`` handler
    (``herdr_inbox_service``), which waits only for another thread's locked section.

    ``post_kill_terminal`` is dispatched AFTER the lock is released, and only when
    this call deleted the row (as ``delete_session`` does): plugin code is
    third-party and unbounded, and on the API path this runs in a worker thread
    with no loop, so ``dispatch_plugin_event`` runs the hook to completion inline.
    Inside the lock, one slow hook would stall every create and teardown of the
    session.

    Returns False when the teardown was deferred (see
    ``dismantle_terminal_runtime``), leaving the row in place for a retry.
    ``end_reason`` is passed through to ``delete_terminal_row``.
    """
    row = get_terminal_metadata(terminal_id)
    session_name = row.get("tmux_session") if row else None
    if not session_name:
        # No row (or no session to lock): nothing a create can be racing with.
        # The unlocked teardown keeps the old behaviour for this case.
        deleted, metadata = _teardown_terminal_locked(terminal_id, registry, end_reason=end_reason)
    else:
        with session_lifecycle_lock(str(session_name)):
            if get_terminal_metadata(terminal_id) is None:
                # Removed while this delete waited for the lock; the remover did
                # the whole teardown (and emitted the event, if it was a delete).
                return True
            deleted, metadata = _teardown_terminal_locked(
                terminal_id, registry, end_reason=end_reason
            )
    if deleted and metadata:
        # The teardown is finished and durable by here; an event that cannot be
        # built must not turn a completed delete into a failure.
        try:
            _emit_post_kill_terminal(registry, terminal_id, metadata)
        except Exception as exc:  # noqa: BLE001 - the delete already succeeded
            logger.warning("Failed to emit post_kill_terminal for %s: %s", terminal_id, exc)
        from cli_agent_orchestrator.services.event_store import maybe_emit_session_ended

        maybe_emit_session_ended(str(session_name), existed=True)
    return deleted


def _delete_terminal_locked(
    terminal_id: str, registry: PluginRegistry | None = None, *, end_reason: str
) -> bool:
    """``delete_terminal``'s teardown, for a caller that already holds the lock.

    The caller must hold ``session_lifecycle_lock`` for the terminal's session
    (or know there is no row to race with); this function takes no lock. It never
    emits ``post_kill_terminal``: ``registry`` only reaches the delegation notice.
    Its callers (the two herdr handlers and the script runner's orphan sweep) pass
    no registry, so they emitted nothing before either.
    """
    return _teardown_terminal_locked(terminal_id, registry, end_reason=end_reason)[0]


def _teardown_terminal_locked(
    terminal_id: str, registry: PluginRegistry | None = None, *, end_reason: str
) -> Tuple[bool, Optional[Dict]]:
    """The teardown itself: ``(deleted, metadata)``; takes no lock, emits no event.

    ``metadata`` is what ``capture_terminal_snapshot`` returned, for the caller to
    build ``post_kill_terminal`` from once it has released the lock.
    """
    from cli_agent_orchestrator.services.memory_briefing import discard_briefing_block

    discard_briefing_block(terminal_id)
    # Tell any caller waiting on this worker before teardown starts. Imported
    # here because delegation_callback_service imports this module.
    try:
        from cli_agent_orchestrator.services import delegation_callback_service

        delegation_callback_service.handle_worker_ended(terminal_id, "was deleted", registry)
    except Exception as exc:  # noqa: BLE001 - deletion must proceed
        logger.warning("delete_terminal: delegation notice failed for %s: %s", terminal_id, exc)
    try:
        metadata = capture_terminal_snapshot(terminal_id)
        if not dismantle_terminal_runtime(terminal_id, metadata):
            logger.warning(
                "Terminal %s cleanup deferred; retaining metadata for a retry", terminal_id
            )
            return False, None
        deleted = delete_terminal_row(terminal_id, metadata, registry=None, end_reason=end_reason)
        return deleted, metadata

    except Exception as e:
        logger.error(f"Failed to delete terminal {terminal_id}: {e}")
        raise


def update_description(terminal_id: str, description: Optional[str]) -> bool:
    """Normalize and validate an operator edit without touching lifecycle facts."""
    from cli_agent_orchestrator.utils.description import normalize_description

    return update_terminal_description(terminal_id, normalize_description(description))
