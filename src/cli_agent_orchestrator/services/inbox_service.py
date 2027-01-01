"""Delivers queued inbox messages when terminals become ready.

Consumer: terminal.{id}.status
"""

import asyncio
import functools
import logging
import re
import secrets
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from cli_agent_orchestrator.backends.base import InputNotSentError, TerminalNotFoundError
from cli_agent_orchestrator.backends.registry import get_backend
from cli_agent_orchestrator.clients.database import (
    close_edges_replied_by,
    fail_orphaned_pending_messages,
    get_pending_messages,
    get_terminal_metadata,
    list_open_message_edges,
    list_pending_receiver_ids_by_provider,
    list_pending_receiver_ids_older_than,
    mark_message_edges_delivered,
    mark_messages_read,
    move_messages,
    record_delivery_failure,
    update_message_status,
)
from cli_agent_orchestrator.constants import (
    EAGER_INBOX_DELIVERY,
    INBOX_BATCH_MAX_CHARS,
    INBOX_BATCH_MIN_AGE_SECONDS,
    INBOX_LATE_MESSAGE_SECONDS,
    INBOX_MAX_DELIVERY_ATTEMPTS,
    INBOX_RECONCILE_GRACE_SECONDS,
    INBOX_SUBMIT_CONFIRM_TIMEOUT,
    INBOX_SUBMIT_CONFIRMATION,
    INBOX_SUBMIT_MAX_RESUBMITS,
    INBOX_SWEEP_FANOUT,
    INBOX_TYPING_MAX_QUIET_TIMES,
    INBOX_TYPING_QUIET_SECONDS,
)
from cli_agent_orchestrator.models.inbox import (
    DeliveryOutcome,
    InboxMessage,
    MessageStatus,
    OrchestrationType,
)
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.models.terminal import (
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalStatus,
)
from cli_agent_orchestrator.plugins import PluginRegistry, PostSendMessageEvent
from cli_agent_orchestrator.providers.manager import provider_manager
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.event_bus import bus
from cli_agent_orchestrator.services.plugin_dispatch import dispatch_plugin_event
from cli_agent_orchestrator.services.status_monitor import status_monitor
from cli_agent_orchestrator.services.terminal_service import (
    TerminalRowMissingError,
    end_pane_hold_if_clear,
    keep_pane_hold,
    note_pane_hold_message,
    pane_hold_retry_ended,
)
from cli_agent_orchestrator.utils.event import terminal_id_from_topic

logger = logging.getLogger(__name__)

# Pending messages exist, but the readiness gate is still closed, or a person types there.
# Also, with or without a message: the delivery lock is not free, and the caller does not wait.
DELIVERY_DEFERRED = -1

# Poll interval for the submit-confirmation wait. Short because the common case
# is a healthy delivery that is already PROCESSING on the first or second read.
# A dropped delivery costs INBOX_SUBMIT_CONFIRM_TIMEOUT for the first wait plus
# one more per recovery actually sent, so up to
# INBOX_SUBMIT_CONFIRM_TIMEOUT * (1 + INBOX_SUBMIT_MAX_RESUBMITS) -- all of it
# on that one terminal's delivery thread, under that terminal's lock.
_SUBMIT_CONFIRM_POLL_INTERVAL = 0.25

# Statuses proving the receiver consumed this delivery (left its ready state).
# WAITING_USER_ANSWER counts: the message was read and the agent is now asking.
_SUBMIT_STARTED_STATUSES = {
    TerminalStatus.PROCESSING,
    TerminalStatus.COMPLETED,
    TerminalStatus.WAITING_USER_ANSWER,
}


def _short_reason(exc: Exception) -> str:
    """One line naming a delivery failure, for the caller's notice."""
    text = " ".join(str(exc).split())
    reason = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    return reason if len(reason) <= 200 else reason[:197] + "..."


# A first character that a receiver's TUI can read as "this is a command": a
# slash command, a shell command, or a Kiro prompt call.
_COMMAND_PREFIXES = ("/", "!", "@")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _age_text(seconds: float) -> str:
    """``seconds`` in its two largest units, rounded down: "12 min", "3 h 12 min", "2 d 4 h"."""
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h"


def _sent_if_late(message: InboxMessage, now: datetime) -> str:
    """ "sent <time>, <age> ago" for a message that waited long, else ""."""
    age = (now - message.created_at).total_seconds()
    if age < INBOX_LATE_MESSAGE_SECONDS:
        return ""
    sent = message.created_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"sent {sent}, {_age_text(age)} ago"


def _text_to_type(message: InboxMessage, now: datetime) -> str:
    """The stored text, with a note in front when the message is late (issue #1904).

    Made for each typing and never stored, so a retry or a restart cannot add
    a second note. It does not start with ``[CAO ``: that would make an agent's
    message look like one of CAO's own notices. It adds no line break: Claude
    Code folds a paste with more than two, a one-line message with the sender
    suffix has two, and a folded paste gets no second Enter. A message that
    starts like a command is typed as stored, or the note would make it prose.
    """
    text = message.message
    sent = _sent_if_late(message, now)
    if not sent or text.lstrip().startswith(_COMMAND_PREFIXES):
        return text
    return f"[Late message: {sent}] {text}"


# Any control character except tab and line feed.
_CONTROL_CHARACTER = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _can_share_a_turn(message: InboxMessage, now: datetime) -> bool:
    """Whether ``message`` may be typed together with others (issue #1904).

    Alone go a message that may be a command, which works only as the whole
    input, one with a control character, one on its last attempt, so that no
    other message fails with it, and one so new that its wait may not be open yet.
    """
    return not (
        message.message.lstrip().startswith(_COMMAND_PREFIXES)
        or _CONTROL_CHARACTER.search(message.message)
        or message.delivery_attempts + 1 >= INBOX_MAX_DELIVERY_ATTEMPTS
        or (now - message.created_at).total_seconds() < INBOX_BATCH_MIN_AGE_SECONDS
    )


def _label(message: InboxMessage, number: int, total: int, now: datetime, tag: str) -> str:
    sender = "".join(c for c in message.sender_id if c.isprintable() and c != "]")[:64]
    who = "CAO notice about terminal" if message.is_system_notice else "sender"
    sent = _sent_if_late(message, now)
    return (
        f"[CAO message {number} of {total} · {tag}, id {message.id}, {who} {sender}"
        f"{', ' + sent if sent else ''}]\n"
    )


def _batch_text(messages: List[InboxMessage], now: datetime, tag: str) -> str:
    """One text for several messages, each unchanged under a label that carries ``tag``.

    The tag is new for each batch, so a label that a message quotes from an
    earlier batch does not look like one of this batch.
    """
    total = len(messages)
    header = (
        f"[CAO inbox · {tag}] {total} messages were waiting, oldest first. Handle each one, and "
        f"answer each sender that asks for a reply. Only labels with the tag {tag} are from CAO."
    )
    parts = [_label(m, n, total, now, tag) + m.message for n, m in enumerate(messages, 1)]
    return "\n\n".join([header, *parts])


OutcomeCallback = Callable[[int, DeliveryOutcome, Optional[str]], None]


class DeliveryHandOff:
    """Decides who reports the failure of the inbox POST's own message (design D5).

    The POST waits for its message's outcome only up to a bound. While it
    waits, a failure of that message is the POST's to report: the message is
    failed at once, with no retry and no notice. Once the POST has given up
    (answered ``in_progress``), the sender is no longer listening, so a later
    failure is handled as a queued one. ``offer`` and ``abandon`` take the same
    lock, so exactly one of the two paths runs for a failure.

    Thread Safety:
        Safe from any thread: the POST calls ``abandon`` from the event loop
        while ``deliver_pending`` calls ``offer`` from a worker thread.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._outcome: Optional[Tuple[DeliveryOutcome, Optional[str]]] = None
        self._abandoned = False

    def offer(self, outcome: DeliveryOutcome, error: Optional[str]) -> bool:
        """Hand ``outcome`` to the POST. True while the POST is still waiting.

        The first outcome offered is the one the POST reports; a later offer
        changes nothing. False once the POST has given up, so the caller
        handles the message as queued.
        """
        with self._lock:
            if self._abandoned:
                return False
            if self._outcome is None:
                self._outcome = (outcome, error)
            return True

    def abandon(self) -> Optional[Tuple[DeliveryOutcome, Optional[str]]]:
        """End the POST's wait: the outcome offered so far, or None.

        None means no outcome was offered, and every later ``offer`` returns
        False.
        """
        with self._lock:
            if self._outcome is None:
                self._abandoned = True
            return self._outcome


def _record_failure(message_id: int, reason: str, *, may_retry: bool = False) -> int:
    """Count a failed attempt; a bookkeeping failure ends the retries rather than looping."""
    try:
        if may_retry:
            return record_delivery_failure(message_id, reason, final=False)
        return record_delivery_failure(message_id, reason)
    except Exception as exc:  # noqa: BLE001 - delivery status must still be set
        logger.warning(f"Could not record the failed attempt for message {message_id}: {exc}")
        from cli_agent_orchestrator.services.event_store import count_gap

        count_gap()
        return INBOX_MAX_DELIVERY_ATTEMPTS


class InboxService:
    """Delivers what waits for a terminal, one paste per IDLE cycle."""

    def __init__(self) -> None:
        # deliver_pending is read(PENDING) → status check → mark DELIVERED → send,
        # so two concurrent calls for the SAME terminal can both read the same
        # oldest row before either marks it. Concurrent callers are real: the
        # status-event consumer and the immediate POST path both dispatch to
        # worker threads, and the OpenCode poller and the reconcile sweep add
        # more. Serialize the whole read→mark→send sequence per terminal; as a
        # side effect this also keeps two pastes from ever interleaving in one
        # pane. This lock is what keeps deliveries single and in order. The mark
        # is also a compare-and-set on PENDING (see _deliver_pending_locked), but
        # that only backs this lock up against a writer outside it. The lock map
        # is tiny (one Lock per terminal id ever delivered to in this process)
        # and is not reaped: terminal ids are bounded by session lifecycle.
        self._delivery_locks_guard = threading.Lock()
        self._delivery_locks: Dict[str, threading.Lock] = {}
        # The last message held for a typing person, per terminal: its id, the time from which
        # its wait counts, and whether the end of that wait is logged.
        self._held_message: Dict[str, Tuple[int, float, bool]] = {}
        # Created on first use by deliver_pending_in_background.
        self._background_pool_guard = threading.Lock()
        self._background_pool: Optional[ThreadPoolExecutor] = None
        # Terminals that a person should look at: since when, and whether that
        # ends when work is seen (not when messages could not be put back).
        self._unconfirmed_guard = threading.Lock()
        self._unconfirmed: Dict[str, Tuple[datetime, bool]] = {}
        # Terminals whose input box may still hold text that got no Enter (#1523): since
        # when, and the text. Not in _unconfirmed: the dialog itself counts as work there.
        self._unsubmitted: Dict[str, Tuple[datetime, str]] = {}
        # The item of ``_unsubmitted`` whose text was in the box of a ready terminal.
        self._seen_waiting: Dict[str, Tuple[datetime, str]] = {}
        # When that text was typed, kept until the next message is typed (withheld_since).
        self._withheld_since: Dict[str, datetime] = {}
        # The last message held for such a text, per terminal, to log it only once.
        self._held_by_text: Dict[str, int] = {}
        # When each terminal was last typed into without a submit confirmation
        # (#1495). Read and written under that terminal's delivery lock.
        self._typed_unconfirmed_at: Dict[str, float] = {}

    def _delivery_lock(self, terminal_id: str) -> threading.Lock:
        with self._delivery_locks_guard:
            lock = self._delivery_locks.get(terminal_id)
            if lock is None:
                lock = threading.Lock()
                self._delivery_locks[terminal_id] = lock
            return lock

    async def run(self, registry: PluginRegistry | None = None) -> None:
        """Consume status events and deliver to each ready terminal on its own task.

        One task per terminal, never one shared await: a delivery now includes
        the submit confirmation (#78), which can hold that terminal's lock for
        INBOX_SUBMIT_CONFIRM_TIMEOUT * (1 + INBOX_SUBMIT_MAX_RESUBMITS) seconds
        when the receiver swallowed the Enter. Awaiting it inline here (as this
        loop did before) stalled delivery to EVERY other terminal for that long
        (PR #1004 review, P2-2). Spawning instead keeps the consumer reading;
        the per-terminal delivery lock still keeps deliveries to one terminal
        in order.

        Events for a terminal whose delivery is still in flight are coalesced
        into a single re-check that runs when that delivery finishes, so a
        burst of status transitions cannot queue a thread per event behind the
        lock -- and the re-check preserves the old semantics, where the later
        event's delivery ran after the earlier one and saw the pending rows it
        left behind.
        """
        queue = bus.subscribe("terminal.*.status")
        logger.info("InboxService started")

        in_flight: Dict[str, asyncio.Task] = {}
        recheck: Set[str] = set()

        def _finished(terminal_id: str, task: "asyncio.Task[None]") -> None:
            in_flight.pop(terminal_id, None)
            if not task.cancelled() and task.exception() is not None:
                logger.error(f"Error in InboxService: {task.exception()}")
            if terminal_id in recheck:
                recheck.discard(terminal_id)
                _spawn(terminal_id)

        def _spawn(terminal_id: str) -> None:
            # deliver_pending does blocking DB + tmux I/O (and now the
            # confirmation wait). Offload it to a worker thread so this consumer
            # keeps yielding to the event loop (StatusMonitor/LogWriter must not
            # be starved — see the threading note in
            # docs/event-driven-architecture.md). The registry is threaded
            # through so status-driven deliveries fire PostSendMessageEvent
            # hooks with the same attribution as the immediate and
            # OpenCode-poller paths.
            task = asyncio.create_task(
                asyncio.to_thread(self.deliver_pending, terminal_id, registry=registry)
            )
            in_flight[terminal_id] = task
            task.add_done_callback(functools.partial(_finished, terminal_id))

        try:
            while True:
                try:
                    event = await queue.get()
                    status_value = event["data"]["status"]
                    if status_value in (
                        TerminalStatus.IDLE.value,
                        TerminalStatus.COMPLETED.value,
                    ):
                        terminal_id = terminal_id_from_topic(event["topic"])
                        if terminal_id in in_flight:
                            recheck.add(terminal_id)
                        else:
                            _spawn(terminal_id)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"Error in InboxService: {e}")
        finally:
            for task in in_flight.values():
                task.cancel()

    def deliver_pending(
        self,
        terminal_id: str,
        registry: PluginRegistry | None = None,
        after_dispatch: Optional[Callable[[], None]] = None,
        source: Optional[str] = None,
        on_outcome: Optional[OutcomeCallback] = None,
        report_to_sender: Optional[int] = None,
        hand_off: Optional[DeliveryHandOff] = None,
        wait_for_lock: bool = True,
        deferred_pane_hold_check: Optional[Callable[[str], None]] = None,
    ) -> int:
        """Deliver what waits for a ready terminal: one paste, of one or several messages.

        ``_next_batch`` says which messages share the paste (issue #1904).
        Return the positive delivered count, or 0 if empty or permanently failed,
        or if the first message was no longer waiting when this call claimed it.
        In that last case other messages can stay queued for the next delivery.
        Return DELIVERY_DEFERRED when the readiness gate or a typing person blocks queued messages,
        or a refused send, or a failure before typing with attempts left
        (INBOX_MAX_DELIVERY_ATTEMPTS), re-queues a message to PENDING with none
        delivered. A final failure leaves nothing queued, so it returns 0.
        With ``wait_for_lock=False``, for a caller on the event loop, a delivery lock
        that is not free also gives DELIVERY_DEFERRED, at once. Nothing is read then,
        so this result does not say that a message waits.
        For a terminal whose input box may hold a text that got no Enter, such a caller
        only starts the delivery in the background, because that reads the pane (#1523).

        ``deferred_pane_hold_check`` replaces the blocking clear-pane check when the
        readiness gate is closed. The herdr TUI event reader uses it to schedule that
        read off its asyncio loop; the tmux and herdr-app paths keep the synchronous
        check because their deliveries already run on worker threads.
        The scheduled read normally runs after this attempt has ended its retry mark, so
        while the terminal stays busy a herdr TUI event does not write the 10-minute
        warning of a hold. A delivery that reads inline does: in practice the next sweep.

        Status comes from the StatusMonitor (the event-driven source of truth).
        Delivery normally happens on IDLE/COMPLETED; providers that accept input
        mid-turn (``accepts_input_while_processing``) also receive messages while
        PROCESSING when ``EAGER_INBOX_DELIVERY`` is on (#251), and while
        WAITING_USER_ANSWER unless the provider's choice widget would eat the
        paste (``blocks_orchestrated_input_while_waiting_user_answer``, #896).
        Every delivery is tagged with a ``send_message`` orchestration type so
        ``terminal_service``'s own guards see machine-originated input (#896);
        when a plugin registry is supplied the originating sender is threaded
        too, so ``PostSendMessageEvent`` hooks fire with correct attribution.

        Where no submit confirmation runs (the setting off, the herdr TUI
        backend), a non-eager delivery is also deferred until the terminal shows
        work on the message typed last, for up to INBOX_SUBMIT_CONFIRM_TIMEOUT
        (#1495).

        ``after_dispatch`` is called exactly once, as soon as the immediate
        dispatch decision is over: right after the paste reached the pane (BEFORE
        the submit confirmation, which can take a long time), or on return when
        nothing was delivered. It lets a caller that only needs to know the
        attempt was made -- the inbox POST -- answer without waiting out a
        confirmation. It is never an acknowledgement that the receiver accepted
        the message.

        ``on_outcome(message_id, outcome, error)`` is called at most once per
        message this call handles: DELIVERED when the paste reached the pane
        (before the submit confirmation), or FAILED, UNCERTAIN or RETRYING when
        it did not. A message left alone (receiver not ready, older messages
        ahead, a person typing, an unresolved pane or a transient refusal that leaves it
        PENDING) gets no call. An exception from the callback is logged and
        never changes the delivery. ``report_to_sender`` names the message
        whose outcome the caller returns to its sender (the inbox POST): that
        message is never retried by the server (reply-delivery-failure D5).
        With a ``hand_off``, that holds only while the POST still waits: a
        failure the hand-off refuses is handled as a queued one.

        Safe to call from any thread: the whole read→mark→send sequence is
        serialized per terminal (see __init__ for why that is load-bearing).
        """
        notified = False

        def notify() -> None:
            nonlocal notified
            if notified or after_dispatch is None:
                return
            notified = True
            after_dispatch()

        lock = self._delivery_lock(terminal_id)
        try:
            if not lock.acquire(blocking=wait_for_lock):
                return DELIVERY_DEFERRED
            try:
                return self._deliver_pending_locked(
                    terminal_id,
                    registry,
                    notify,
                    source=source,
                    on_outcome=on_outcome,
                    report_to_sender=report_to_sender,
                    hand_off=hand_off,
                    deferred_pane_hold_check=deferred_pane_hold_check,
                    on_event_loop=not wait_for_lock,
                )
            finally:
                # Only the attempt that got the lock may end the retry it marked.
                try:
                    pane_hold_retry_ended(terminal_id)
                finally:
                    lock.release()
        finally:
            notify()

    def _deliver_pending_locked(
        self,
        terminal_id: str,
        registry: PluginRegistry | None,
        after_dispatch: Callable[[], None] = lambda: None,
        source: Optional[str] = None,
        on_outcome: Optional[OutcomeCallback] = None,
        report_to_sender: Optional[int] = None,
        hand_off: Optional[DeliveryHandOff] = None,
        deferred_pane_hold_check: Optional[Callable[[str], None]] = None,
        on_event_loop: bool = False,
    ) -> int:
        """Return 0 if empty or failed, DELIVERY_DEFERRED if deferred, or the delivered count.

        0 can also mean that messages stay queued: the first one was no longer
        waiting when this call claimed it, so the next delivery starts over.
        DELIVERY_DEFERRED means messages are queued but a person types or the readiness gate is
        still closed, or a refused send, or a failure before typing with attempts
        left, re-queues a message to PENDING with none delivered. A final
        failure (attempts used up, uncertain, a permanent refusal) leaves
        nothing queued to retry and returns the delivered count. A positive
        count records messages handed to the pane.
        """
        reported: Set[int] = set()

        def report(message_id: int, outcome: DeliveryOutcome, error: Optional[str]) -> None:
            if on_outcome is None or message_id in reported:
                return
            reported.add(message_id)
            try:
                on_outcome(message_id, outcome, error)
            except Exception as exc:  # noqa: BLE001 - a caller's callback never fails a delivery
                logger.warning(f"Delivery outcome callback failed for message {message_id}: {exc}")

        messages = get_pending_messages(terminal_id, limit=1)
        if on_event_loop and terminal_id in self._unsubmitted:
            # A hung pane read would hold up the events of every other terminal.
            self.deliver_pending_in_background(terminal_id, registry)
            return DELIVERY_DEFERRED if messages else 0
        if not messages:
            # A ready event or the sweep, after a person submitted the text: ends its item.
            self.unsubmitted_text_waits(terminal_id)
            return 0
        keep_pane_hold(terminal_id, messages[0].id, messages[0].created_at)

        status = status_monitor.get_status(terminal_id)
        eager = False
        delivered_count = 0
        requeued_pending = False
        if status not in (TerminalStatus.IDLE, TerminalStatus.COMPLETED):
            # Not ready on the normal path. Eager delivery (#251) lets providers
            # that accept input mid-turn receive messages while PROCESSING or
            # WAITING_USER_ANSWER; only in that case do we need the provider.
            eager_eligible = False
            if EAGER_INBOX_DELIVERY and status in (
                TerminalStatus.PROCESSING,
                TerminalStatus.WAITING_USER_ANSWER,
            ):
                provider = provider_manager.get_provider(terminal_id)
                eager_eligible = provider is not None and getattr(
                    provider, "accepts_input_while_processing", False
                )
                # ...except into an open dialog on a provider whose choice widget
                # EATS pasted text (#896). WAITING_USER_ANSWER on claude_code means
                # an AskUserQuestion/approval dialog is up: the Ink Select consumes
                # the paste as the answer and the trailing Enter submits whichever
                # option is highlighted. The message would be marked DELIVERED, the
                # agent would never see it, and a decision reserved for a human
                # would have been made by an inbox message. The provider already
                # declares this with the same property send_input's guard reads, so
                # gate on the capability rather than banning the state outright.
                if status == TerminalStatus.WAITING_USER_ANSWER and getattr(
                    provider, "blocks_orchestrated_input_while_waiting_user_answer", False
                ):
                    eager_eligible = False
            if not eager_eligible:
                if deferred_pane_hold_check is None:
                    end_pane_hold_if_clear(terminal_id)
                else:
                    deferred_pane_hold_check(terminal_id)
                return DELIVERY_DEFERRED
            eager = True

        confirm = INBOX_SUBMIT_CONFIRMATION and not eager
        # Event-inbox backends whose service delivers off the event loop
        # (herdr-app) run the submit confirmation too. They have no output
        # generation, so pickup is judged by a transition from the status read
        # just before each dispatch, as the first-task path does for them
        # (terminal_service._wait_for_post_dispatch_start).
        native_confirm = (
            confirm
            and get_backend().supports_event_inbox()
            and get_backend().event_inbox_confirms_submit() is True
        )
        # The herdr TUI backend skips the confirmation (see below).
        will_confirm = native_confirm or (confirm and not get_backend().supports_event_inbox())

        if not eager and not will_confirm and self._own_input_not_started(terminal_id):
            # The ready status above can be older than the last message: no
            # confirmation held the lock until the receiver started on it (#1495).
            return DELIVERY_DEFERRED

        # Before the first step with an effect: a held message is left as it is.
        if self.unsubmitted_text_waits(terminal_id):
            if self._held_by_text.get(terminal_id) != messages[0].id:
                self._held_by_text[terminal_id] = messages[0].id
                logger.info(
                    "Message %s waits: the input box of terminal %s may still hold a "
                    "message that was typed and not submitted",
                    messages[0].id,
                    terminal_id,
                )
            return DELIVERY_DEFERRED
        waits = self._person_is_typing(terminal_id, messages[0].id)
        if waits:
            return DELIVERY_DEFERRED

        if not eager and list_open_message_edges([messages[0].id]):
            # A new question. Whoever waits for the turn before it gets that answer now,
            # while it is still on the screen (#1936). That module imports this one.
            from cli_agent_orchestrator.services import delegation_callback_service

            try:
                delegation_callback_service.try_twice(
                    lambda: delegation_callback_service.evaluate_completion(
                        terminal_id, registry, delivery_lock_held=True
                    )
                )
            except Exception as exc:  # noqa: BLE001 - the callers are told after the next turn
                logger.warning(
                    "Could not forward the last answer of %s: %s", terminal_id, type(exc).__name__
                )

        # Mark DELIVERED before sending (#164). send_input() types into the tmux
        # pane; that output flows back through the FIFO/StatusMonitor pipeline and
        # can re-emit an IDLE/COMPLETED status event, re-entering deliver_pending.
        # If the messages were still PENDING then, they would be delivered twice.
        # Marking them DELIVERED first closes that window; the except path resets
        # them to FAILED.
        #
        # The mark is a claim: it succeeds only for a row that is still PENDING,
        # and only rows this call claimed are sent (#406, #709). Under the
        # per-terminal lock a row read above is normally still PENDING here, so
        # this is defence in depth for a writer outside that lock, such as a
        # second process on the same database (which utils/server_lock.py
        # refuses to start). The paths below that put a message back to PENDING
        # only ever touch rows claimed here.
        #
        # What is typed (#1904) is chosen before the claim: a failure here must
        # not strand a claimed message. It costs only the company or the note.
        now = _utc_now()
        tag = secrets.token_hex(3)
        batch = messages[:1]
        typed = combined = batch[0].message
        try:
            typed = _text_to_type(batch[0], now)
            # None: the box can't be read, so the message goes alone. A second look could show
            # a draft, and the message would go into it all the same.
            if confirm and waits is not None:
                batch = self._next_batch(terminal_id, batch[0], now, tag)
        except Exception as exc:  # noqa: BLE001 - the stored text is still deliverable
            logger.warning(f"Could not prepare what waits for {terminal_id}: {exc}")
        if len(batch) > 1:
            # One commit: a claim that fails half way leaves every message PENDING.
            claimed = move_messages(
                [m.id for m in batch], MessageStatus.PENDING, MessageStatus.DELIVERED
            )
            batch = [m for m in batch if m.id in claimed]
        elif batch and not update_message_status(
            batch[0].id, MessageStatus.DELIVERED, expected_status=MessageStatus.PENDING
        ):
            return 0
        if not batch:
            return 0
        # Only the first is left when the others were marked as read or got a wait just now.
        together = len(batch) > 1
        if together:  # cannot fail: ``_next_batch`` made every label already
            combined = "\n".join(m.message for m in batch)
            typed = _batch_text(batch, now, tag)

        self.unconfirmed_since()  # this input replaces the one that it asks about
        left_there = self._unsubmitted.get(terminal_id)  # mid-turn, or a box that can never be read

        # What is typed differs from the stored text only for a late message and
        # for messages typed together (#1904); any other dispatch is exactly the
        # call it was before.
        typed_text = typed if typed != combined else None
        extra: Dict[str, Any] = {} if typed_text is None else {"typed_text": typed_text}
        try:
            pre_dispatch_status = status_monitor.get_status(terminal_id) if native_confirm else None
            # Taken from dispatch_input's return value -- sampled AFTER the
            # monitor is armed and the rolling buffer cleared, before any key
            # reaches the pane (terminal_service.py:4008-4022). That is the
            # only correct boundary: anything sampled earlier (e.g. a plain
            # output_generation() call before send_input) can be exceeded by
            # unrelated output that lands in the window before send_input
            # does its provider work and clears the buffer, which would let a
            # swallowed Enter read as confirmed -- the exact failure this
            # gate exists to catch.
            if registry is None:
                # Still tagged send_message (#896) so dispatch_input's
                # WAITING_USER_ANSWER guard sees machine-originated input on
                # this path too; only the plugin attribution differs (no
                # registry means no PostSendMessageEvent, so sender_id has
                # nothing to attribute and is left off).
                boundary = terminal_service.dispatch_input(
                    terminal_id,
                    combined,
                    orchestration_type=OrchestrationType.SEND_MESSAGE,
                    **extra,
                )
            else:
                if together:
                    extra["published"] = [(m.sender_id, m.message) for m in batch]
                boundary = terminal_service.dispatch_input(
                    terminal_id,
                    combined,
                    registry=registry,
                    sender_id=batch[0].sender_id,
                    orchestration_type=OrchestrationType.SEND_MESSAGE,
                    **extra,
                )
            self._forget_unsubmitted(terminal_id, left_there)  # gone, or submitted by this Enter
            if terminal_id not in self._unsubmitted:
                self._withheld_since.pop(terminal_id, None)
            if not eager and not will_confirm:
                self._typed_unconfirmed_at[terminal_id] = time.monotonic()
            # Name the trigger when the caller supplied one: an event-driven
            # delivery and a reconciliation-sweep delivery are otherwise
            # indistinguishable here, which is exactly how a dead event path
            # (herdr 0.9.x pane.updated) went unnoticed.
            logger.info(
                "Delivered %d message(s) to terminal %s%s",
                len(batch),
                terminal_id,
                f" (trigger: {source})" if source else "",
            )
            delivered_count += len(batch)
            for message in batch:
                report(message.id, DeliveryOutcome.DELIVERED, None)
            # The text is typed: nothing below can make it undelivered. A
            # failure in the caller's callback or in the confirmation is
            # logged, and the batch stays DELIVERED, armed and settled.
            seen = True
            try:
                # The paste is in the pane: the immediate-delivery caller may
                # answer now. Everything below is confirmation and recovery.
                after_dispatch()
                # Delegation edges opened by this batch are armed only after the
                # submit confirmation has run. An edge armed on the paste alone
                # could be evaluated while the receiver's screen still holds
                # the previous answer, before it shows the new turn. They are armed even
                # when the confirmation gives up, because pickup can lag
                # delivery by more than that wait. The evaluator's own check
                # that the receiver started on its last input keeps an
                # unpicked delivery from forwarding the previous answer, and
                # its pickup timeout tells the caller if it never starts.
                if confirm:
                    if not will_confirm:
                        # The herdr TUI backend pushes live-event delivery
                        # inline on its single asyncio event loop thread
                        # (herdr_inbox_service.py's _event_loop -> _deliver). The
                        # settle-retry path is offloaded via asyncio.to_thread,
                        # but this on-event path is not, so _confirm_submitted's
                        # blocking time.sleep() here would stall that whole
                        # session's event processing for up to
                        # INBOX_SUBMIT_CONFIRM_TIMEOUT * (1 + INBOX_SUBMIT_MAX_RESUBMITS)
                        # seconds. Skip confirmation there until the live-event
                        # path is driven off-loop too (tracked as a follow-up to
                        # the delivery-ready-signal work) -- the drop stays
                        # undetected on herdr, same as before this fix, instead
                        # of freezing the session.
                        logger.debug(
                            "Skipping inbox submit confirmation for terminal %s: "
                            "event-inbox backend delivery runs on the API event loop",
                            terminal_id,
                        )
                    else:
                        # Still holding the per-terminal delivery lock,
                        # deliberately: the pile-up in #78 ({MSG1}{MSG2} in one
                        # composer) is a second delivery landing while the first
                        # sits unsubmitted. The lock only DELAYS that second
                        # delivery until this confirmation ends; what prevents
                        # the pile-up is a recovery that submits the first paste
                        # (bare Enter), which needs the provider to read its
                        # composer -- see _confirm_submitted. Other terminals
                        # are not held: each delivery runs on its own thread.
                        # Eager delivery is excluded because its receiver was
                        # already PROCESSING -- "left the ready state" proves
                        # nothing there.
                        seen = False
                        seen = self._confirm_submitted(
                            terminal_id,
                            combined,
                            boundary,
                            # A batch typed again must not send its events again.
                            registry=None if together else registry,
                            sender_id=batch[0].sender_id,
                            native=native_confirm,
                            pre_dispatch_status=pre_dispatch_status,
                            typed_text=typed_text,
                            enter_on_paste_token=together,
                        )
            except Exception as exc:  # noqa: BLE001 - the paste already landed
                logger.warning(
                    f"Delivered {len(batch)} message(s) to terminal {terminal_id}, "
                    f"but the step after the paste failed: {exc}"
                )
            if together and not seen:
                self._list_unconfirmed(terminal_id, batch, "no work was seen", now)
            self._arm_message_edges(terminal_id, batch)
            from cli_agent_orchestrator.services.event_store import emit

            for message in batch:
                emit(
                    "message.delivered",
                    subject_type="message",
                    subject_id=str(message.id),
                    payload={"inbox_id": message.id, "attempts": message.delivery_attempts + 1},
                )
            self._settle_reply_edges(terminal_id, batch)
        except TerminalNotFoundError as e:
            # Pane not resolvable yet (e.g. a herdr pane that isn't mapped
            # for this window). Treat as transient: reset to PENDING so the
            # reconcile sweep retries rather than marking FAILED. These were
            # optimistically set to DELIVERED above. (#271 semantic.)
            requeued_pending = self._put_back(terminal_id, batch, report)
            logger.warning(
                f"Pane not resolvable for terminal {terminal_id}; leaving "
                f"{len(batch)} message(s) {'pending for retry' if requeued_pending else 'lost'}: {e}"
            )
        except TerminalInputBlockedError as e:
            # send_input's own guard refused. For a dialog this is transient
            # -- the terminal flipped to WAITING_USER_ANSWER between the
            # status gate above and the paste, and a human will answer it --
            # so reset to PENDING for the reconcile sweep rather than FAILED,
            # which would strand the message permanently (#896). The other
            # raise site (provider process gone, status ERROR) is terminal:
            # keep FAILED there, since no later sweep can ever deliver it.
            #
            # Branch on the exception's own reason, not a second status read:
            # on herdr, status_monitor.get_status() shells out to the herdr CLI
            # and returns UNKNOWN on any error, which would misclassify a
            # provably-transient dialog refusal as FAILED and strand it anyway.
            #
            # A Kiro terminal this server is still initializing has not passed
            # its identity check yet (#1074); that is transient too, and the
            # reconcile sweep delivers once the check has been recorded.
            if e.reason in (
                TerminalInputBlockedReason.WAITING_USER_ANSWER,
                TerminalInputBlockedReason.IDENTITY_PENDING,
            ):
                requeued_pending = self._put_back(terminal_id, batch, report)
                if e.dialog_unreported_by_status:
                    note_pane_hold_message(terminal_id, batch[0].id, batch[0].created_at)
                # WARNING, except for a pane-check hold already logged
                # once (#896): this retry repeats while the dialog is open.
                logger.log(
                    logging.DEBUG if e.repeat_of_logged_hold else logging.WARNING,
                    f"Terminal {terminal_id} cannot take input yet; leaving "
                    f"{len(batch)} message(s) {'pending for retry' if requeued_pending else 'lost'}: {e}",
                )
            else:
                # Refused before typing, and no later attempt can succeed.
                # Nothing goes back to PENDING, so this never defers.
                self._fail_batch(
                    terminal_id,
                    batch,
                    e,
                    not_sent=True,
                    retryable=False,
                    report_to_sender=report_to_sender,
                    hand_off=hand_off,
                    report=report,
                    registry=registry,
                    reason="the terminal refused input"
                    + (f" ({e.reason.value})" if e.reason else ""),
                )
        except Exception as e:
            if self._fail_batch(
                terminal_id,
                batch,
                e,
                not_sent=isinstance(e, InputNotSentError),
                # A terminal with no row cannot take a later attempt either.
                retryable=not isinstance(e, TerminalRowMissingError),
                report_to_sender=report_to_sender,
                hand_off=hand_off,
                report=report,
                registry=registry,
            ):
                requeued_pending = True

        if delivered_count == 0 and requeued_pending:
            return DELIVERY_DEFERRED
        return delivered_count

    def _own_input_not_started(self, terminal_id: str) -> bool:
        """Whether the terminal may still be about to start on what was typed here unconfirmed.

        False once INBOX_SUBMIT_CONFIRM_TIMEOUT has passed: a lost paste or a
        swallowed Enter never shows work, and must not block the inbox for good.
        Only reads, never waits: the herdr TUI backend delivers on its event
        loop. Caller holds the terminal's delivery lock.
        """
        typed_at = self._typed_unconfirmed_at.get(terminal_id)
        if typed_at is None or status_monitor.started_on_last_input(terminal_id) is not False:
            return False
        sent_at = status_monitor.last_input_at(terminal_id)
        if sent_at is None or sent_at > typed_at:  # a key or a direct send since, not ours
            return False
        return time.monotonic() < sent_at + INBOX_SUBMIT_CONFIRM_TIMEOUT

    def _next_batch(
        self, terminal_id: str, first: InboxMessage, now: datetime, tag: str
    ) -> List[InboxMessage]:
        """The oldest waiting messages that may share one paste; ``first`` alone if none may.

        In order, without a gap: the batch ends before the first message that
        has to go alone (``_can_share_a_turn``) or that would take the text past
        INBOX_BATCH_MAX_CHARS. The claim (``move_messages``) ends it before a
        question too: CAO reads a plain-text answer from the screen, one per
        turn (#1936), so a question has a turn of its own.

        Only where captures show the input box, and only into an empty one: then
        a lost Enter can be told from a draft that was there before. A draft also
        starts the time of a held message again (``_person_is_typing``), because
        this send can still fail, and the message then waits again.
        """
        if not _can_share_a_turn(first, now) or get_backend().batches_inbox_messages() is not True:
            return [first]
        if not getattr(provider_manager.get_provider(terminal_id), "batches_inbox_messages", False):
            return [first]
        waiting = get_pending_messages(terminal_id, limit=100)
        if [m.id for m in waiting[:1]] != [first.id]:
            return []  # another one is the first now: the next delivery starts over
        batch: List[InboxMessage] = []
        size = len(_batch_text([], now, tag))
        for message in waiting:
            if not _can_share_a_turn(message, now):
                break
            size += len(_label(message, 100, 100, now, tag)) + len(message.message) + 4
            if size > INBOX_BATCH_MAX_CHARS:
                break
            batch.append(message)
        if len(batch) < 2:
            return [first]
        empty = terminal_service.input_box_is_empty(terminal_id)
        held, _, logged = self._held_message.get(terminal_id, (None, 0.0, False))
        if empty is False and held == first.id:
            self._held_message[terminal_id] = (first.id, time.monotonic(), logged)
        return batch if empty is True else [first]

    def _person_is_typing(self, terminal_id: str, message_id: int) -> Optional[bool]:
        """Whether a message waits: a person used the window just now, and may have a draft there.

        A paste would join that draft, and its Enter would submit both. A box that is
        known to be empty holds no draft, if it is in the pane that gets the paste. One that
        cannot be read may hold one: ``message_id`` then waits for a limited time, see
        INBOX_TYPING_MAX_QUIET_TIMES. It counts from the first check that holds the message,
        and again from each check that sees a draft, or another pane that gets the paste.
        The log names the message once when its wait starts, and once more if the limit ends it.

        None if only that limit ends the wait: the box may still hold a draft.
        """
        backend = get_backend()
        # A backend with an event inbox cannot tell: spare it the read of the database.
        if INBOX_TYPING_QUIET_SECONDS <= 0 or backend.supports_event_inbox() is True:
            return False
        try:
            metadata = get_terminal_metadata(terminal_id)
            if not metadata:
                return False
            window = (metadata["tmux_session"], metadata["tmux_window"])
            if backend.has_recent_client_input(*window, INBOX_TYPING_QUIET_SECONDS) is not True:
                return False
        except Exception as exc:  # noqa: BLE001 - if the error lasts, the dispatch reports it
            logger.warning(
                "Could not check if a person types in terminal %s: %s",
                terminal_id,
                type(exc).__name__,
            )
            return False
        empty = terminal_service.input_box_is_empty(terminal_id, input_pane=True)
        if empty:
            return False
        now = time.monotonic()
        held, since, logged = self._held_message.get(terminal_id, (None, now, False))
        if held != message_id:
            since, logged = now, False
            logger.info(
                "Message %s waits: a person used the window of terminal %s in the last %s s, "
                "and its input box is not known to be empty",
                message_id,
                terminal_id,
                INBOX_TYPING_QUIET_SECONDS,
            )
        elif empty is False:
            since = now
        over = now - since >= INBOX_TYPING_MAX_QUIET_TIMES * INBOX_TYPING_QUIET_SECONDS
        if over and not logged:
            logger.info(
                "Message %s waits no longer: for %d s no check saw a draft, and CAO cannot read "
                "the input box of terminal %s",
                message_id,
                now - since,
                terminal_id,
            )
        self._held_message[terminal_id] = (message_id, since, logged or over)
        return None if over else True

    def _put_back(
        self, terminal_id: str, messages: List[InboxMessage], report: OutcomeCallback
    ) -> bool:
        """Return claimed messages to PENDING, several in one commit. False if that failed twice.

        They then stay DELIVERED although nothing was typed, so a person has to know.
        """
        from cli_agent_orchestrator.services.delegation_callback_service import try_twice

        ids = [m.id for m in messages]
        try:
            if len(ids) == 1:
                try_twice(lambda: update_message_status(ids[0], MessageStatus.PENDING))
            else:
                try_twice(
                    lambda: move_messages(ids, MessageStatus.DELIVERED, MessageStatus.PENDING)
                )
            return True
        except Exception as exc:  # noqa: BLE001 - the delivery must end in order
            reason = f"not typed, and could not be queued again: {_short_reason(exc)}"
            self._list_unconfirmed(terminal_id, messages, reason, _utc_now(), ends=False)
            for message_id in ids:
                report(message_id, DeliveryOutcome.FAILED, reason)
            return False

    def _list_unconfirmed(
        self, terminal_id: str, messages: List[InboxMessage], why: str, now: datetime, ends=True
    ) -> None:
        """Log messages that may not have arrived, and list their terminal for a person."""
        ids = [m.id for m in messages]
        logger.error("Messages %s to %s may not have arrived: %s", ids, terminal_id, why)
        with self._unconfirmed_guard:
            if not ends or terminal_id not in self._unconfirmed:
                self._unconfirmed[terminal_id] = (now, ends)

    def note_enter_withheld(self, terminal_id: str, text: str) -> None:
        """List a terminal where CAO typed a text and kept back its Enter (#1523).

        ``dispatch_input`` calls this for any orchestrated input, also during a
        delivery that holds the delivery lock. Safe from any thread.
        """
        with self._unconfirmed_guard:
            since, _ = self._unsubmitted.get(terminal_id, (_utc_now(), ""))
            self._unsubmitted[terminal_id] = (since, text)
            self._withheld_since[terminal_id] = since

    def _forget_unsubmitted(self, terminal_id: str, entry: Optional[Tuple[datetime, str]]) -> None:
        """Drop ``entry``, but not one that another send has made meanwhile."""
        with self._unconfirmed_guard:
            if entry is not None and self._unsubmitted.get(terminal_id) is entry:
                del self._unsubmitted[terminal_id]
                self._seen_waiting.pop(terminal_id, None)

    def unsubmitted_text_waits(self, terminal_id: str) -> Optional[bool]:
        """Whether the next message would join a text that got no Enter (#1523).

        Reads the pane only for a terminal that ``note_enter_withheld`` listed. A box
        without the text ends its item once the agent is ready. ``None``: the text may be
        there, but CAO can never read this CLI's box, or the pane is back at its shell,
        and waiting would block the inbox for good.
        """
        entry = self._unsubmitted.get(terminal_id)
        if entry is None:
            return False
        held = terminal_service.input_box_may_hold(terminal_id, entry[1])
        # subset-ok: only IDLE/COMPLETED end the turn that the dialog was in
        ready = (TerminalStatus.IDLE, TerminalStatus.COMPLETED)
        if status_monitor.get_status(terminal_id) not in ready and get_terminal_metadata(
            terminal_id
        ):
            return held
        if held is False:
            # If the text was never seen after that turn, nothing tells what became of it.
            if self._seen_waiting.get(terminal_id) is not entry:
                status_monitor.note_input_not_submitted(terminal_id)
            self._forget_unsubmitted(terminal_id, entry)
        elif held and terminal_service.input_box_is_empty(terminal_id) is False:
            status_monitor.note_input_not_submitted(terminal_id)
            self._seen_waiting[terminal_id] = entry
        return held

    def withheld_since(self, terminal_id: str, waits: Optional[bool]) -> Optional[datetime]:
        """When CAO typed the text that got no Enter, also if it has left the box since (#1523).

        A turn that ended later ends the waits from before that time. ``waits`` is the answer
        of ``unsubmitted_text_waits``. ``None`` also while the text should be in the box but
        the box is not on screen: a dialog can still be open there.
        """
        if waits and self._seen_waiting.get(terminal_id) is not self._unsubmitted.get(terminal_id):
            return None
        return self._withheld_since.get(terminal_id)

    def unconfirmed_since(self) -> Dict[str, datetime]:
        """Terminals whose messages may not have arrived, and since when (``GET /needs-you``).

        One that has shown work since is forgotten here, unless its messages
        could not be put back or its text got no Enter (``unsubmitted_text_waits``
        ends that one). Safe from any thread.
        """
        with self._unconfirmed_guard:
            for terminal_id, (_, ends) in list(self._unconfirmed.items()):
                if ends and status_monitor.started_on_last_input(terminal_id) is True:
                    del self._unconfirmed[terminal_id]
            listed = {terminal_id: since for terminal_id, (since, _) in self._unconfirmed.items()}
            return {**{t: since for t, (since, _) in self._unsubmitted.items()}, **listed}

    def mark_read(
        self, terminal_id: str, message_ids: List[int], registry: PluginRegistry | None = None
    ) -> Optional[List[int]]:
        """Mark ``terminal_id``'s own pending messages as read, so they are never typed.

        Waits settle as if the messages had been typed now. Returns the ids
        this call marked; ids that are not the terminal's or not pending are
        ignored. Returns None, with nothing marked, unless the terminal is
        PROCESSING: a pending message is what holds back an idle terminal's own
        "went idle" notice, so marking it there would send the terminal's
        previous answer to its caller.

        Takes no delivery lock: a delivery and this call both change a row only
        while it is PENDING, so exactly one of them gets it. Blocking; safe
        from any thread.
        """
        if status_monitor.get_status(terminal_id) != TerminalStatus.PROCESSING:
            return None
        marked = mark_messages_read(terminal_id, message_ids)
        if not marked:
            return []
        self._settle_reply_edges(terminal_id, marked)
        ids = [message.id for message in marked]
        logger.info(f"Terminal {terminal_id} marked inbox message(s) as read: {ids}")
        from cli_agent_orchestrator.services.event_store import emit

        for message in marked:
            emit(
                "message.read",
                subject_type="message",
                subject_id=str(message.id),
                payload={"inbox_id": message.id},
            )
        # Typing a message tells the plugins about it; these are never typed.
        try:
            session = (get_terminal_metadata(terminal_id) or {}).get("tmux_session")
            for message in marked:
                dispatch_plugin_event(
                    registry,
                    "post_send_message",
                    PostSendMessageEvent(
                        session_id=session,
                        sender=message.sender_id,
                        receiver=terminal_id,
                        message=message.message,
                        orchestration_type=OrchestrationType.SEND_MESSAGE,
                    ),
                )
        except Exception as exc:  # noqa: BLE001 - the messages are marked; the caller must hear it
            logger.warning(f"Could not tell plugins what {terminal_id} read: {exc}")
        return ids

    def deliver_pending_in_background(
        self, terminal_id: str, registry: PluginRegistry | None = None
    ) -> "Future[None]":
        """Queue ``deliver_pending`` for ``terminal_id`` on a shared pool and return at once.

        For a caller that has already stored the message and must not wait out
        the submit confirmation, which holds an idle receiver for
        INBOX_SUBMIT_CONFIRM_TIMEOUT per attempt when it does not start. This is
        the split the inbox POST endpoint makes: the message is stored, so the
        caller's answer is already true, and the delivery and its confirmation
        carry on by themselves. ``registry`` is passed through, so
        PostSendMessageEvent fires as it does for the POST. A failure is logged,
        never raised.

        The pool has INBOX_SWEEP_FANOUT workers, the bound the sweeps fan out
        over, so a burst (a session teardown with many waiting callers) cannot
        start a thread per message. Deliveries to one receiver still run one at
        a time under its lock, so a burst to one busy receiver can hold every
        worker and delay deliveries to others until it drains.

        Shutdown: the pool's workers are joined at interpreter exit, so exit
        waits for queued and running deliveries, each up to a full submit
        confirmation. A process killed between a message being marked
        DELIVERED and its paste leaves it DELIVERED but never typed; the inbox
        POST path has the same window.

        Returns the delivery's future, so a test can wait on it.

        Thread Safety:
            Safe from any thread.
        """

        def deliver() -> None:
            try:
                self.deliver_pending(terminal_id, registry=registry)
            except Exception as e:  # noqa: BLE001 - nobody waits on this future
                logger.warning(f"Background delivery to {terminal_id} failed: {e}")

        with self._background_pool_guard:
            if self._background_pool is None:
                self._background_pool = ThreadPoolExecutor(
                    max_workers=INBOX_SWEEP_FANOUT, thread_name_prefix="cao-deliver"
                )
            pool = self._background_pool
        return pool.submit(deliver)

    def _fail_batch(
        self,
        terminal_id: str,
        batch: List[InboxMessage],
        error: Exception,
        *,
        not_sent: bool,
        retryable: bool,
        report_to_sender: Optional[int],
        hand_off: Optional[DeliveryHandOff],
        report: OutcomeCallback,
        registry: PluginRegistry | None,
        reason: Optional[str] = None,
    ) -> bool:
        """Retry, or fail for good and report, each message of a batch whose delivery failed.

        A queued message that failed before anything was typed goes back to
        PENDING until INBOX_MAX_DELIVERY_ATTEMPTS attempts have failed. The
        message whose outcome goes back to its sender (``report_to_sender``),
        a message that may have been typed, and a permanent refusal are failed
        at once. Every failed attempt is counted on its message. If several
        messages may have been typed, the terminal is listed for a person.

        Args:
            terminal_id: The receiver.
            batch: The messages of the failed dispatch.
            error: What the dispatch raised.
            not_sent: True when nothing of the batch can have been typed.
            retryable: False for a refusal no later attempt can get past.
            report_to_sender: Id of the message the inbox POST reports on.
            hand_off: The POST's hand-off for that message; when it refuses
                the failure, the message is handled as queued.
            report: Outcome reporter of this ``deliver_pending`` call.
            registry: Plugin registry for the failure notices.
            reason: Text for the notices; derived from ``error`` when None.

        Returns:
            True when a message went back to PENDING for another attempt, so
            the caller can report the delivery as deferred.
        """
        reason = reason or _short_reason(error)
        final_outcome = DeliveryOutcome.FAILED if not_sent else DeliveryOutcome.UNCERTAIN
        final: List[InboxMessage] = []
        reported_ids: Set[int] = set()
        if len(batch) > 1 and not not_sent:
            self._list_unconfirmed(terminal_id, batch, reason, _utc_now())
        back: List[InboxMessage] = []
        for message in batch:
            reported = message.id == report_to_sender and (
                hand_off is None or hand_off.offer(final_outcome, reason)
            )
            if reported:
                reported_ids.add(message.id)
            attempts = _record_failure(
                message.id,
                reason,
                may_retry=not_sent
                and retryable
                and not reported
                and message.delivery_attempts + 1 < INBOX_MAX_DELIVERY_ATTEMPTS,
            )
            if not_sent and retryable and not reported and attempts < INBOX_MAX_DELIVERY_ATTEMPTS:
                back.append(message)
                logger.warning(
                    f"Message {message.id} to {terminal_id} not delivered "
                    f"(attempt {attempts} of {INBOX_MAX_DELIVERY_ATTEMPTS}), retrying: {reason}"
                )
                continue
            final.append(message)
        # First the way back, so that an error with a failed message strands no other.
        requeued = bool(back) and self._put_back(terminal_id, back, report)
        for message in back if requeued else []:
            report(message.id, DeliveryOutcome.RETRYING, reason)
        for message in final:
            logger.error(f"Failed to deliver message {message.id} to {terminal_id}: {error}")
            try:
                update_message_status(message.id, MessageStatus.FAILED)
            except Exception as exc:  # noqa: BLE001 - it stays DELIVERED, so a person has to know
                why = f"{reason}; could not be marked as failed: {_short_reason(exc)}"
                self._list_unconfirmed(terminal_id, [message], why, _utc_now(), ends=False)
            report(message.id, final_outcome, reason)
        if final:
            self._report_failed_messages(
                terminal_id,
                final,
                reason,
                uncertain=not not_sent,
                reported_ids=reported_ids,
                registry=registry,
            )
        return requeued

    @staticmethod
    def _report_failed_messages(
        terminal_id: str,
        messages: List[InboxMessage],
        reason: str,
        *,
        uncertain: bool,
        reported_ids: Set[int],
        registry: PluginRegistry | None,
    ) -> None:
        """Settle the edges of messages failed for good and tell whoever must know.

        See ``delegation_callback_service.handle_messages_failed``. Imported
        here because that module imports this one. Best-effort: a failure must
        not change the messages' FAILED status.
        """
        try:
            from cli_agent_orchestrator.services import delegation_callback_service

            delegation_callback_service.handle_messages_failed(
                terminal_id,
                messages,
                reason,
                uncertain=uncertain,
                reported_ids=reported_ids,
                registry=registry,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not report failed messages for {terminal_id}: {exc}")

    @staticmethod
    def _settle_reply_edges(terminal_id: str, batch: List[InboxMessage]) -> None:
        """Close as replied the edges whose reply this batch delivered (design D1).

        Bookkeeping, like arming: a failure here must not mark a delivered
        batch FAILED.
        """
        try:
            if close_edges_replied_by([m.id for m in batch]):
                # Imported here because that module imports this one. The
                # receiver of a delivered reply is the caller whose wait ended.
                from cli_agent_orchestrator.services import delegation_callback_service

                delegation_callback_service.refresh_waiting_labels([terminal_id])
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not settle reply edges for {terminal_id}: {exc}")

    @staticmethod
    def _arm_message_edges(terminal_id: str, batch: List[InboxMessage]) -> None:
        """Arm the send_message delegation edges opened by ``batch``.

        Arming is bookkeeping. A failure here must not reach the delivery's
        exception handlers, which would mark a delivered batch as FAILED.
        """
        try:
            mark_message_edges_delivered([m.id for m in batch])
        except Exception as arm_exc:  # noqa: BLE001
            logger.warning(f"Could not arm delegation edges for {terminal_id}: {arm_exc}")

    @contextmanager
    def hold_delivery_if_idle(self, terminal_id: str) -> Iterator[bool]:
        """Hold the terminal's delivery lock if no delivery holds it; yield whether held.

        A delivery marks its messages DELIVERED before it types them, and the
        receiver's status stays at its latched IDLE or COMPLETED until the new
        turn shows. A reader that must not mistake that window for a finished
        turn (the delegation callback) holds this while it decides. It never
        waits: a delivery in flight yields False, and the caller retries on a
        later status event or sweep.

        Thread Safety:
            Safe from any thread. Must not be held while delivering to the same
            terminal: the lock is not reentrant.
        """
        lock = self._delivery_lock(terminal_id)
        held = lock.acquire(blocking=False)
        try:
            yield held
        finally:
            if held:
                lock.release()

    def _wait_for_pickup(
        self,
        terminal_id: str,
        boundary: int,
        *,
        native: bool = False,
        pre_dispatch_status: TerminalStatus | None = None,
    ) -> bool:
        """Wait for a started status that is EVIDENCE OF THIS DELIVERY.

        Mirrors ``terminal_service._wait_for_post_dispatch_start`` (the
        deferred-init path's confirmation) in synchronous form, and for the same
        reason: a status VALUE cannot say when it was earned. A COMPLETED latched
        from the receiver's previous turn satisfies "not ready" instantly, so the
        causal pair from ``status_observation`` is required -- the generation the
        status was EARNED at must exceed the delivery boundary.

        The herdr TUI backend never gets here: it pushes delivery inline on
        its own asyncio event loop thread, so ``_deliver_pending_locked`` skips
        confirmation for it rather than block that loop (see the caller).

        ``native`` (herdr-app, which delivers off the loop): status is derived
        on demand and has no output generation, so ``boundary`` cannot be
        used. The rule is the first-task path's for event-inbox backends
        (``terminal_service._wait_for_post_dispatch_start``): a started status
        counts if it is PROCESSING or differs from ``pre_dispatch_status``, the
        reading taken just before the dispatch. Native activity after the send
        (herdr-core reported ``working``, ``status_monitor.started_on_last_input``)
        also counts: herdr-core's terminal.send itself waits up to 5 s for the
        agent to start, so a short turn can be over before the wait begins.
        """
        deadline = time.monotonic() + INBOX_SUBMIT_CONFIRM_TIMEOUT
        pending_generation = None
        while True:
            observation = status_monitor.status_observation(terminal_id)
            if native:
                if (
                    observation.status in _SUBMIT_STARTED_STATUSES
                    and (
                        observation.status == TerminalStatus.PROCESSING
                        or observation.status != pre_dispatch_status
                    )
                ) or status_monitor.started_on_last_input(terminal_id) is True:
                    return True
            elif (
                observation.status in _SUBMIT_STARTED_STATUSES
                and observation.output_generation is not None
                and observation.output_generation > boundary
            ):
                if observation.status != TerminalStatus.PROCESSING:
                    return True
                # A draft repaint can earn PROCESSING without a submit.
                # Read a visible draft at most once per stamp. Recovery rechecks
                # the live composer after the usual timeout before it sends Enter.
                if observation.output_generation != pending_generation:
                    pending = terminal_service.inbox_draft_pending(terminal_id)
                    if pending is False:
                        return True
                    # Read an unreadable box again on the next poll. A running
                    # spinner can keep the same stamp for seconds.
                    if pending:
                        pending_generation = observation.output_generation
            if time.monotonic() >= deadline:
                return False
            time.sleep(_SUBMIT_CONFIRM_POLL_INTERVAL)

    def _confirm_submitted(
        self,
        terminal_id: str,
        message: str,
        boundary: int,
        *,
        registry: PluginRegistry | None,
        sender_id: str | None,
        native: bool = False,
        pre_dispatch_status: TerminalStatus | None = None,
        typed_text: str | None = None,
        enter_on_paste_token: bool = False,
    ) -> bool:
        """Confirm the receiver began processing this delivery; re-submit if not.

        Reuses ``terminal_service.redeliver_dropped_message_with_boundary`` --
        the same decision helper the deferred-init (#479/#496) and synchronous
        step (#562) paths use -- so the three delivery paths share one notion of
        what a dropped send looks like and how to recover from it. The recovery
        is bare Enter when the text is still visible in the receiver's composer
        (only the Enter was swallowed), a full re-send when the provider read
        its composer and the text is NOT there and the provider is
        probe-capable, and nothing at all otherwise. Providers that opt into
        whole-draft matching allow only a bare Enter and only
        while the entire message is still in the box.

        Both gates are on on purpose. ``full_resend_requires_probe``: without a
        direct status probe there is no way to tell "paste dropped" from "the
        agent already read it and the prompt scrolled away", and re-pasting an
        inbox message into a working agent delivers the same instruction twice.
        ``full_resend_requires_composer_evidence``: a full re-send pastes into
        the composer without clearing it, so unless the provider can show the
        composer does not still hold the first paste, the re-send would join the
        two copies and submit both (PR #1004 review, P2-3). A provider with
        neither ``extract_current_composer`` nor a probe therefore gets no
        recovery at all, only the log line; which providers those are is
        enumerated in ``TestInboxRecoveryCoverageByProvider``
        (test/services/test_inbox_service.py). ``screen_may_show_previous_turn``:
        an inbox receiver usually still shows its last turn's completion
        marker, so a probe that cannot tell turns apart must not read that as
        pickup.

        Returns True when the delivery was confirmed (or the receiver was found
        already working), False when it stayed unconfirmed. The message is left
        DELIVERED either way: it HAS been typed into the pane, so reverting it to
        PENDING would let the reconcile sweep paste it a second time.

        ``typed_text`` is what was typed when that was not ``message`` (a late
        message, or several together): the composer is compared with it.
        ``enter_on_paste_token`` is for messages typed together: one paste token
        of exactly their size, in a box that was empty, gets one bare Enter.
        """

        def picked_up(since: int) -> bool:
            # ``native``: judged against the pre-dispatch reading every time, as
            # the first-task path keeps one reading across its resubmits.
            return self._wait_for_pickup(
                terminal_id, since, native=native, pre_dispatch_status=pre_dispatch_status
            )

        if picked_up(boundary):
            return True

        for attempt in range(1, INBOX_SUBMIT_MAX_RESUBMITS + 1):
            logger.warning(
                "Inbox delivery to %s shows no pickup %ss after send — "
                "attempting recovery (attempt %d)",
                terminal_id,
                INBOX_SUBMIT_CONFIRM_TIMEOUT,
                attempt,
            )
            try:
                already_started, new_boundary = (
                    terminal_service.redeliver_dropped_message_with_boundary(
                        terminal_id,
                        message,
                        attempt,
                        full_resend_requires_probe=True,
                        full_resend_requires_composer_evidence=True,
                        screen_may_show_previous_turn=True,
                        registry=registry,
                        sender_id=sender_id,
                        orchestration_type=OrchestrationType.SEND_MESSAGE,
                        typed_text=typed_text,
                        enter_on_paste_token=enter_on_paste_token,
                        exact_paste_token=True,
                    )
                )
            except Exception:
                # A failed recovery is not a failed delivery: the message was
                # typed into the pane and is already DELIVERED. Log and stop.
                logger.warning(
                    "Inbox redelivery to %s failed (attempt %d)",
                    terminal_id,
                    attempt,
                    exc_info=True,
                )
                return False
            if already_started:
                # The helper's direct probe found the receiver running under a
                # lagging cached status (#496): delivery is confirmed.
                return True
            if new_boundary is None:
                # The helper deliberately sent nothing (not probe-capable, or
                # execution evidence was ambiguous). Waiting again would only
                # burn another timeout against the same unchanged state.
                return False
            # The recency bar advances per attempt: evidence has to be earned
            # after THIS re-submission, not after the original send.
            boundary = new_boundary
            if picked_up(boundary):
                return True

        logger.error(
            "Inbox delivery to %s is unconfirmed after %d recovery attempt(s); "
            "the message may be sitting unsubmitted in the agent's prompt",
            terminal_id,
            INBOX_SUBMIT_MAX_RESUBMITS,
        )
        return False

    def _deliver_to_each(
        self,
        terminal_ids: Iterable[str],
        registry: PluginRegistry | None,
        failure_label: str,
        source: Optional[str] = None,
    ) -> None:
        """Run ``deliver_pending`` for every receiver, in parallel, failures isolated.

        The sweeps used to walk receivers one after another. With the submit
        confirmation inside each delivery, one receiver that swallowed its Enter
        held the whole sweep for up to a full confirmation cycle per such
        receiver (PR #1004 review, P2-2). Fan out instead; the per-terminal lock
        keeps this from racing the status-event and POST paths.
        """
        ids = list(terminal_ids)
        if not ids:
            return
        with ThreadPoolExecutor(max_workers=min(len(ids), INBOX_SWEEP_FANOUT)) as pool:
            futures = {
                pool.submit(
                    self.deliver_pending, terminal_id, registry=registry, source=source
                ): terminal_id
                for terminal_id in ids
            }
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as e:
                    logger.debug(f"{failure_label} failed for {futures[future]}: {e}")

    def poll_opencode_pending_messages(self, registry: PluginRegistry | None = None) -> None:
        """Poll OpenCode terminals for pending inbox messages.

        OpenCode-specific wakeup path for providers whose pipe-pane logs do not
        change after the TUI settles, so the FIFO-driven StatusMonitor may not
        emit an IDLE/COMPLETED transition to trigger delivery on its own.
        """
        self._deliver_to_each(
            list_pending_receiver_ids_by_provider(ProviderType.OPENCODE_CLI.value),
            registry,
            "OpenCode inbox poll",
            source="opencode-poll",
        )

    def reconcile_orphaned_messages(self, registry: PluginRegistry | None = None) -> None:
        """Re-attempt delivery for messages stuck in PENDING past the grace window.

        Provider-agnostic safety net for issue #131: when a receiving terminal is
        already idle, the immediate (on POST) delivery path may miss on a stale
        status, and an idle terminal produces no new output so the event-driven
        StatusMonitor never emits an IDLE/COMPLETED event to wake delivery —
        leaving the message orphaned. This sweep finds any such message and routes
        it back through the normal delivery gate (``deliver_pending``).

        Only messages older than ``INBOX_RECONCILE_GRACE_SECONDS`` are considered,
        so the sweep never competes with the fast paths for freshly queued
        messages — it only adopts ones they have already missed.

        Messages whose receiver terminal row is gone are not retried — but they
        are no longer left claiming PENDING either (#708): they are failed and
        logged, so an operator can tell an undeliverable message apart from one
        that is about to be delivered.

        A terminal with text that got no Enter (#1523) is checked too: a person who
        submits it in an idle terminal causes no status event either.
        """
        try:
            orphaned = fail_orphaned_pending_messages(INBOX_RECONCILE_GRACE_SECONDS)
            if orphaned:
                logger.warning(
                    "Failed %d pending inbox message(s) whose receiver terminal no longer "
                    "exists: %s",
                    len(orphaned),
                    ", ".join(orphaned),
                )
        except Exception as e:
            logger.error(f"Failed to sweep orphaned inbox messages: {e}")

        self._deliver_to_each(
            dict.fromkeys(
                [
                    *list_pending_receiver_ids_older_than(INBOX_RECONCILE_GRACE_SECONDS),
                    *list(self._unsubmitted),
                ]
            ),
            registry,
            "Inbox reconciliation",
            source="reconcile-sweep",
        )


inbox_service = InboxService()
