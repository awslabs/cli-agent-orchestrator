"""Cleanup service for old terminals, messages, and logs."""

import fcntl
import logging
import os
import shutil
import stat
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Dict, NoReturn, Optional

from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome
from cli_agent_orchestrator.backends.registry import get_backend
from cli_agent_orchestrator.clients.database import (
    IdempotencyKeyModel,
    InboxModel,
    SessionLocal,
    TerminalModel,
    delete_old_handoff_results,
)
from cli_agent_orchestrator.constants import (
    LOG_DIR,
    MEMORY_BASE_DIR,
    RETENTION_DAYS,
    TERMINAL_LOG_DIR,
)
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.manager import provider_manager
from cli_agent_orchestrator.services.fifo_reader import fifo_manager
from cli_agent_orchestrator.services.memory_format import parse_index_entry
from cli_agent_orchestrator.services.status_monitor import status_monitor

if TYPE_CHECKING:
    from cli_agent_orchestrator.services.memory_service import MemoryService
    from cli_agent_orchestrator.services.settings_service import IdleTimeoutSettings

logger = logging.getLogger(__name__)


def stale_terminal_runtime_is_live(terminal: TerminalModel) -> bool:
    """Is the agent behind this aged-out registry row still running? (#708)

    Retention selects rows on ``last_active``, which is written ONLY on input
    delivery (``send_input`` / ``send_special_key``), so a perfectly healthy
    agent that nobody has messaged for ``RETENTION_DAYS`` is indistinguishable
    by that column from an abandoned one. Deleting its row does not stop it --
    ``delete_terminal_row`` drops the registry record without killing the tmux
    window or the provider process -- but it does make it permanently
    UNADDRESSABLE: ``create_inbox_message`` rejects a receiver with no row, and
    ``list_pending_receiver_ids_older_than`` inner-joins ``terminals``, so every
    message already PENDING for that receiver silently leaves the
    reconciliation sweep forever while still reporting PENDING.

    Fails CLOSED. ``cleanup_terminal_exact(..., close=False)`` proves identity
    from the terminal's own ``@cao_terminal_id`` option rather than its
    (reusable) session/window name, and only ``ABSENT`` -- positive proof no
    live object carries this id -- is read as "gone". Both ``STILL_PRESENT``
    and ``UNKNOWN`` (an unreadable listing, an ambiguous identity, or any
    other unanswerable lookup) are treated as live and retained, because a
    wrong "gone" is irreversible and silent whereas a wrong "live" only
    defers the row's deletion to the next sweep.
    """
    backend = get_backend()
    terminal_id = str(terminal.id)
    session_name = str(terminal.tmux_session)
    window_name = str(terminal.tmux_window)
    try:
        result = backend.cleanup_terminal_exact(terminal_id, session_name, window_name, close=False)
    except Exception as exc:  # noqa: BLE001 — unanswerable liveness fails closed
        logger.warning(
            "Could not establish liveness for stale terminal %s (%s:%s); retaining it: %s",
            terminal_id,
            session_name,
            window_name,
            exc,
        )
        return True

    if result.outcome == TerminalCleanupOutcome.ABSENT:
        return False
    if result.outcome == TerminalCleanupOutcome.UNKNOWN:
        logger.warning(
            "Could not establish liveness for stale terminal %s (%s:%s); retaining it: %s",
            terminal_id,
            session_name,
            window_name,
            result.detail,
        )
    return True


def _raise_walk_error(error: OSError) -> NoReturn:
    """Raise an error that :func:`os.walk` reports, so a directory it cannot list stops it.

    :param error: The error from listing a directory.
    :raises OSError: Always: ``error`` itself.
    """
    raise error


def _newest_mtime(root: Path) -> float:
    """Return the newest ``lstat().st_mtime`` of ``root`` and of every path below it.

    The walk does not follow symlinks.

    :param root: The directory to walk.
    :returns: The newest modification time, as a POSIX timestamp.
    :raises OSError: A directory could not be listed, or the age of a path could not be read.
    """
    newest = 0.0
    for dirpath, dirnames, filenames in os.walk(
        root, topdown=True, onerror=_raise_walk_error, followlinks=False
    ):
        base = Path(dirpath)
        for path in (base, *(base / name for name in (*dirnames, *filenames))):
            newest = max(newest, path.lstat().st_mtime)
    return newest


def _make_dirs_owner_writable(root: Path) -> None:
    """Give the owner full access to ``root`` and to every directory below it.

    Vibe 3.2 keeps copies of its own plugin packages under ``sessions/plugins/packages/``
    with the read-only modes of their pinned checkout, and :func:`shutil.rmtree` cannot
    unlink an entry of a directory that the owner cannot write. File modes stay as they are:
    unlinking a file needs write access on its directory only, and a file can be a hard
    link whose mode is shared with a path outside ``root``. The walk does not follow
    symlinks, so no directory outside ``root`` changes.

    :param root: The directory about to be deleted.
    :raises OSError: A directory could not be listed, or its mode could not be read or
        changed.
    """
    for dirpath, _, _ in os.walk(root, topdown=True, onerror=_raise_walk_error, followlinks=False):
        mode = stat.S_IMODE(os.lstat(dirpath).st_mode)
        if (mode & stat.S_IRWXU) != stat.S_IRWXU:
            os.chmod(dirpath, mode | stat.S_IRWXU)


def _cleanup_old_vibe_dirs(
    vibe_root: Path, cutoff_ts: float, terminal_service_mod: ModuleType
) -> int:
    """Delete the Mistral Vibe session stores of gone terminals that aged out.

    ``VibeCliProvider.cleanup`` keeps ``logs/vibe/<terminal-id>/`` (the session store,
    which is the agent's chat, and the MCP descriptor cache) when the terminal is deleted,
    so nothing else ever removes it. A directory is deleted only when no path in it was
    modified since ``cutoff_ts`` AND its terminal row is gone.

    Fails CLOSED: a path whose age cannot be read, a subdirectory that cannot be listed, or
    an unanswerable row lookup keeps the directory, because a wrong "gone" deletes the chat
    for good whereas a wrong "keep" only defers the deletion to the next sweep. A row that
    still exists keeps it too, which covers a live terminal and a retained deferred-init
    tombstone alike. No error leaves this function, so the later steps of
    :func:`cleanup_old_data` still run: an unreadable ``vibe_root`` skips the sweep with a
    warning, and an entry that cannot be inspected is kept.

    :param vibe_root: ``LOG_DIR / "vibe"``, with one child directory per terminal id.
    :param cutoff_ts: POSIX timestamp; a directory with a path modified at or after it
        is kept.
    :param terminal_service_mod: The ``terminal_service`` module, passed in because
        :func:`cleanup_old_data` imports it lazily.
    :returns: The number of directories deleted.
    """
    try:
        if not vibe_root.is_dir() or vibe_root.is_symlink():
            return 0
        # Listed in full here: iterdir() is lazy, and its error would surface in the loop.
        entries = list(vibe_root.iterdir())
    except OSError as exc:
        logger.warning("Could not list %s; skipping the Vibe session sweep: %s", vibe_root, exc)
        return 0
    deleted = 0
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            # A directory's own st_mtime moves only when its direct entries change,
            # while Vibe writes each turn under sessions/unified/<sid>/journal/.
            newest_mtime = _newest_mtime(entry)
        except OSError as exc:
            logger.warning("Could not read the age of %s; retaining it: %s", entry, exc)
            continue
        if newest_mtime >= cutoff_ts:
            continue
        try:
            if terminal_service_mod.get_terminal_metadata(entry.name) is not None:
                continue
        except Exception as exc:  # noqa: BLE001 — an unanswerable lookup fails closed
            logger.warning(
                "Could not look up terminal %s; retaining its Vibe session directory: %s",
                entry.name,
                exc,
            )
            continue
        # Caught per entry: an escaping error would skip the rest of cleanup_old_data.
        try:
            _make_dirs_owner_writable(entry)
            shutil.rmtree(entry)
        except OSError as exc:
            logger.warning("Could not delete Vibe session directory %s: %s", entry, exc)
            continue
        deleted += 1
    logger.info(f"Deleted {deleted} old Vibe session directories")
    return deleted


def cleanup_old_data():
    """Clean up terminals, inbox messages, and log files older than RETENTION_DAYS."""
    try:
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
        logger.info(
            f"Starting cleanup of data older than {RETENTION_DAYS} days (before {cutoff_date})"
        )

        # Clean up old terminals. Deferred-init external-owner/failure rows are
        # lifecycle tombstones: age alone must never erase failure truth before
        # the external owner acknowledges it. Ordinary stale rows keep the
        # historical FIFO/status/Grok cleanup posture, but row deletion now
        # flows through terminal_service.delete_terminal_row so lifecycle
        # sidecars are removed atomically with the registry record instead of
        # being orphaned by a bulk SQL DELETE.
        with SessionLocal() as db:
            old_terminals = list(
                db.query(TerminalModel).filter(TerminalModel.last_active < cutoff_date).all()
            )

        from cli_agent_orchestrator.services import terminal_service

        deleted_terminals = 0
        for terminal in old_terminals:
            terminal_id = str(terminal.id)
            try:
                if terminal_service.should_retain_deferred_failure_tombstone(terminal_id):
                    logger.info(
                        "Retaining old deferred-init terminal %s until external-owner cleanup",
                        terminal_id,
                    )
                    continue
            except Exception as exc:  # noqa: BLE001 — uncertain ownership fails closed
                logger.warning(
                    "Could not establish deferred-init ownership for stale terminal %s; "
                    "retaining it: %s",
                    terminal_id,
                    exc,
                )
                continue

            # Age is not death (#708). A live agent's row is the only thing
            # that makes it addressable, so never age one out.
            if stale_terminal_runtime_is_live(terminal):
                logger.info(
                    "Retaining aged-out terminal %s: its runtime is still live", terminal_id
                )
                continue

            fifo_manager.stop_reader(terminal_id)
            status_monitor.clear_terminal(terminal_id)
            if (
                terminal.provider in terminal_service.STALE_ROW_CLEANUP_PROVIDERS
                and provider_manager.cleanup_provider(terminal_id) is False
            ):
                logger.warning(
                    "Retaining stale %s terminal %s while cleanup is deferred",
                    terminal.provider,
                    terminal_id,
                )
                continue

            try:
                metadata = terminal_service.get_terminal_metadata(terminal_id)
                if terminal_service.delete_terminal_row(
                    terminal_id, metadata, registry=None, end_reason="stale_cleanup"
                ):
                    deleted_terminals += 1
            except Exception as exc:  # noqa: BLE001 — retention sweep is best-effort
                logger.warning("Failed to delete stale terminal %s: %s", terminal_id, exc)

        logger.info(f"Deleted {deleted_terminals} old terminals from database")

        # Clean up old inbox messages
        with SessionLocal() as db:
            deleted_messages = (
                db.query(InboxModel).filter(InboxModel.created_at < cutoff_date).delete()
            )
            db.commit()
            logger.info(f"Deleted {deleted_messages} old inbox messages from database")

        # Clean up old idempotency-key mappings (review on PR #634, issue
        # #616): these are never swept elsewhere, so without this they grow
        # unbounded with terminal-creation rate.
        with SessionLocal() as db:
            deleted_keys = (
                db.query(IdempotencyKeyModel)
                .filter(IdempotencyKeyModel.created_at < cutoff_date)
                .delete()
            )
            from cli_agent_orchestrator.decisions.settings import load_settings
            from cli_agent_orchestrator.decisions.store import DecisionStore

            try:
                decision_cutoff = datetime.now(timezone.utc) - timedelta(
                    days=load_settings().retention_days
                )
                DecisionStore(sessions=SessionLocal).purge(before=decision_cutoff, session=db)
            except Exception:
                logger.warning("Failed to clean up old decision records")
            db.commit()
            logger.info(f"Deleted {deleted_keys} old idempotency keys from database")

        # Clean up old terminal log files
        terminal_logs_deleted = 0
        if TERMINAL_LOG_DIR.exists():
            for pattern in ("*.log", "*.scrollback", "*.snapshot.json"):
                for log_file in TERMINAL_LOG_DIR.glob(pattern):
                    if log_file.stat().st_mtime < cutoff_date.timestamp():
                        log_file.unlink()
                        terminal_logs_deleted += 1
        logger.info(f"Deleted {terminal_logs_deleted} old terminal log files")

        # Clean up old server log files
        server_logs_deleted = 0
        if LOG_DIR.exists():
            for log_file in LOG_DIR.glob("*.log"):
                if log_file.stat().st_mtime < cutoff_date.timestamp():
                    log_file.unlink()
                    server_logs_deleted += 1
            _cleanup_old_vibe_dirs(LOG_DIR / "vibe", cutoff_date.timestamp(), terminal_service)
        logger.info(f"Deleted {server_logs_deleted} old server log files")

        # Clean up old handoff result records (issue #447).
        handoff_cutoff = cutoff_date
        try:
            deleted_handoff = delete_old_handoff_results(handoff_cutoff)
            logger.info(f"Deleted {deleted_handoff} old handoff result records")
        except Exception as e:
            logger.warning(f"Failed to clean up old handoff results: {e}")

        logger.info("Cleanup completed successfully")

    except Exception as e:
        logger.error(f"Error during cleanup: {e}")
    finally:
        try:
            from cli_agent_orchestrator.services.settings_service import is_tasks_enabled

            if is_tasks_enabled():
                from cli_agent_orchestrator.services.task_service import release_orphans

                release_orphans()
        except Exception as exc:
            logger.warning("Task orphan sweep failed: %s", type(exc).__name__)

    # Data Foundation P0: outside the shared try, so a failed sweep above cannot
    # skip it (spawn_edges has no other pruner). It never raises.
    from cli_agent_orchestrator.services import data_foundation

    deleted_edges = data_foundation.prune_expired_spawn_edges()
    logger.info(f"Deleted {deleted_edges} old spawn edges")


# =============================================================================
# Idle-timeout sweep (#89)
# =============================================================================

# How often the sweep runs. The window is in minutes, as for the keep reaper.
IDLE_SWEEP_INTERVAL_SECONDS = 60

# Statuses that count as "not working". A terminal in any other status is never closed.
QUIET_STATUSES = frozenset({TerminalStatus.IDLE.value, TerminalStatus.COMPLETED.value})

# The last invalid-block message logged, so a typo warns once, not once a minute.
_last_invalid_idle_setting: Optional[str] = None


def _idle_timeout_settings() -> "Optional[IdleTimeoutSettings]":
    """The idle-timeout setting, or None when it is off or invalid (a typo means off)."""
    global _last_invalid_idle_setting
    from cli_agent_orchestrator.services import settings_service

    try:
        settings = settings_service.get_idle_timeout_settings()
    except settings_service.IdleTimeoutSettingsError as exc:
        if str(exc) != _last_invalid_idle_setting:
            _last_invalid_idle_setting = str(exc)
            logger.warning("%s; closing idle agents is OFF until it is fixed", exc)
        else:
            logger.debug("%s; closing idle agents is still OFF", exc)
        return None
    _last_invalid_idle_setting = None
    return settings if settings.enabled else None


def log_idle_timeout_posture() -> None:
    """Log the idle-timeout setting once at server start when it is on or invalid."""
    from cli_agent_orchestrator.services import settings_service

    try:
        settings = settings_service.get_idle_timeout_settings()
    except settings_service.IdleTimeoutSettingsError as exc:
        logger.error(
            "%s is invalid: %s. Closing idle agents stays OFF until you fix it.",
            settings_service.IDLE_TIMEOUT_SETTING,
            exc,
        )
        return
    if settings.enabled:
        logger.info("closing idle agents: ON (after %d idle minutes)", settings.idle_minutes)


def _status_outcome(status: Optional[str]) -> Optional[str]:
    """Why this status keeps a terminal open, or ``None`` when it is quiet."""
    if status is None or status == TerminalStatus.UNKNOWN.value:
        return "unknown"
    return None if status in QUIET_STATUSES else "busy"


def _why_not_idle(terminal_id: str, cutoff: datetime) -> Optional[str]:
    """The first reason to leave this terminal open, or ``None`` to close it.

    Every fact is read here, at decision time. The caller holds the terminal's inbox
    delivery lock: a delivery marks its message DELIVERED before typing it, while the
    status still shows the previous turn.
    """
    from cli_agent_orchestrator.clients import database

    metadata = database.get_terminal_metadata(terminal_id)
    if not metadata or not metadata.get("caller_id"):
        return "not_eligible"
    if database.get_kept_terminal(terminal_id) is not None:
        return "kept"
    if database.get_pending_inbox_counts([terminal_id]).get(terminal_id):
        return "pending_inbox"
    if database.list_open_edges_out_of(terminal_id):
        return "waiting"
    quiet_from = database.get_quiet_since([terminal_id], QUIET_STATUSES)[terminal_id]
    if quiet_from is None:
        return "no_record"
    last_active = metadata.get("last_active")
    if quiet_from > cutoff or (last_active is not None and last_active > cutoff):
        return "recent"
    # Last, and only for a terminal about to be closed: unlike the cached reading, this
    # one sees work the provider still has running behind an idle prompt, and on Herdr it
    # asks the backend.
    return _status_outcome(status_monitor.get_status(terminal_id).value)


def sweep_idle_terminals(registry: Any = None) -> Dict[str, int]:
    """Close child agents idle longer than ``terminal.idle_timeout.idle_minutes`` (#89).

    One pass; never raises; returns counts by outcome. Does nothing while the setting
    is off or invalid. A terminal is closed only when ALL of these hold, and is
    otherwise counted under one reason that does not:

    * it is a child (its row records the agent that created it, ``caller_id``) and not
      a deferred-init row (``not_eligible``): a root terminal is what a person drives;
    * it is not kept by ``terminal.keep_finished`` (``kept``): the keep reaper owns it;
    * its status is idle or completed (``busy``, or ``unknown`` when CAO cannot say, so
      an unreadable status never counts as in use);
    * it has no pending inbox message (``pending_inbox``) and none being delivered
      (``busy``);
    * it is not itself waiting for a reply from another terminal (``waiting``): a
      supervisor that assigned work is idle until its workers answer;
    * its quiet stretch started, by the status rows, at least the window ago, and no
      input was delivered since (``recent``). With no status row in its current launch
      there is no start to measure from (``no_record``).

    The close goes through ``terminal_service.delete_terminal`` with
    ``end_reason="idle_timeout"``, like any other delete (``closed``, or ``deferred``
    when the teardown could not finish). The terminal's delivery lock is held from the
    decision to the end of the delete, so no message can be typed into a terminal that is
    about to be killed. The delete never takes that lock: its notice to the caller is
    delivered in the background, under the caller's own lock.
    """
    counts: Counter[str] = Counter()
    try:
        settings = _idle_timeout_settings()
        if settings is None:
            return {}
        from cli_agent_orchestrator.services import needs_you, terminal_service
        from cli_agent_orchestrator.services.inbox_service import inbox_service

        cutoff = datetime.now(timezone.utc) - timedelta(minutes=settings.idle_minutes)
        for row in needs_you.rows_with_status():
            terminal_id = row["id"]
            try:
                if (
                    row.get("deferred_init_failure")
                    or row.get("deferred_init_external_owner")
                    or row.get("deferred_init_runtime_reclaimed")
                ):
                    counts["not_eligible"] += 1
                    continue
                # The cached status settles most terminals without a further read.
                reason = _status_outcome(row.get("status"))
                if reason is not None:
                    counts[reason] += 1
                    continue
                with inbox_service.hold_delivery_if_idle(terminal_id) as held:
                    reason = _why_not_idle(terminal_id, cutoff) if held else "busy"
                    if reason is not None:
                        counts[reason] += 1
                    elif terminal_service.delete_terminal(
                        terminal_id, registry, end_reason="idle_timeout"
                    ):
                        counts["closed"] += 1
                        logger.info("Closed idle agent %s", terminal_id)
                    else:
                        counts["deferred"] += 1
            except Exception as exc:  # noqa: BLE001 — one terminal must not stop the pass
                logger.warning("idle sweep: terminal %s: %s", terminal_id, exc)
                counts["errors"] += 1
    except Exception as exc:  # noqa: BLE001 — a maintenance pass never raises
        logger.warning("idle sweep pass failed: %s", exc)
        counts["errors"] += 1
    result = dict(counts)
    if result.get("closed") or result.get("deferred") or result.get("errors"):
        logger.info("idle sweep: %s", result)
    return result


# =============================================================================
# Memory Cleanup — tiered retention
# =============================================================================

# Scope-keyed retention policy. ``user`` and ``feedback`` memory_types
# are operator-curated and stay forever regardless of scope. Anything
# else expires per the scope of the entry.
SCOPE_RETENTION_DAYS: dict[str, int | None] = {
    "global": None,
    "agent": None,
    "project": None,
    "session": 14,
    "federated": None,
}
PERMANENT_MEMORY_TYPES: frozenset[str] = frozenset({"user", "feedback"})


async def cleanup_expired_memories() -> None:
    """Delete expired memories based on scope-keyed retention policy.

    - session scope: 14 days
    - project scope: never expires
    - global scope:  never expires
    - agent scope:   never expires
    - memory_type ``user`` or ``feedback``: never expires (regardless of scope)

    Idempotent — safe to run multiple times.
    """
    import asyncio

    try:
        now = datetime.now(timezone.utc)
        expired_count = 0

        if not MEMORY_BASE_DIR.exists():
            return

        # Lazy-import to avoid circular imports at module level
        from cli_agent_orchestrator.services.memory_service import MemoryService
        from cli_agent_orchestrator.services.vault.binding import (
            ScopeBinding,
            VaultBinding,
            VaultConfigUnavailableError,
            _load_vault_config,
            resolve,
        )

        memory_service = MemoryService(base_dir=MEMORY_BASE_DIR)
        try:
            vault_config = _load_vault_config()
        except VaultConfigUnavailableError as exc:
            logger.warning(
                "vault configuration unavailable; expiring native copies only: %s",
                exc,
            )
            vault_config = None
        resolved_bindings: dict[tuple[str, str | None], ScopeBinding] = {}
        refused_bindings: set[tuple[str, str | None]] = set()

        # Walk project dirs: {MEMORY_BASE_DIR}/{project_dir}/wiki/index.md
        # Glob and parse are sync I/O; offload to a thread so the event
        # loop stays responsive when there are many projects.
        index_paths = await asyncio.to_thread(lambda: list(MEMORY_BASE_DIR.glob("*/wiki/index.md")))
        for index_path in index_paths:
            expired_entries = await asyncio.to_thread(_find_expired_entries, index_path, now)
            if not expired_entries:
                continue

            for entry in expired_entries:
                try:
                    effective_scope_id = entry["scope_id"]
                    binding_key = (entry["scope"], effective_scope_id)
                    if vault_config is not None:
                        resolved_binding = resolved_bindings.get(binding_key)
                        if resolved_binding is None:
                            resolved_binding = resolve(
                                entry["scope"],
                                effective_scope_id,
                                vault_config=vault_config,
                            )
                            resolved_bindings[binding_key] = resolved_binding

                        if isinstance(resolved_binding, VaultBinding):
                            if binding_key not in refused_bindings:
                                logger.warning(
                                    "vault-bound memory retention preserves vault note "
                                    "scope=%s scope_id=%s",
                                    entry["scope"],
                                    effective_scope_id,
                                )
                                refused_bindings.add(binding_key)
                    deleted = await asyncio.to_thread(
                        _forget_sync,
                        memory_service,
                        entry["key"],
                        entry["scope"],
                        effective_scope_id,
                        expected_line=entry["index_line"],
                    )
                    if not deleted:
                        continue
                    expired_count += 1
                    logger.info(
                        f"Expired memory: key={entry['key']} scope={entry['scope']} "
                        f"type={entry['memory_type']}"
                    )
                except Exception as e:
                    logger.warning(f"Failed to expire memory key={entry['key']}: {e}")

        if expired_count > 0:
            logger.info(f"Memory cleanup: expired {expired_count} memories")
        else:
            logger.debug("Memory cleanup: no expired memories found")

    except Exception as e:
        logger.error(f"Error during memory cleanup: {e}")


def _forget_sync(
    memory_service: "MemoryService",
    key: str,
    scope: str,
    scope_id: str | None,
    *,
    expected_line: str,
) -> bool:
    """Expire an unchanged native topic in a worker thread."""
    from cli_agent_orchestrator.services.memory_service import _is_memory_enabled

    # Lock the exact native file in the same order as store()
    # (topic, then index). A busy topic can wait until the next cleanup.
    if scope in ("session", "agent") and not scope_id:
        return False
    # As in forget(): a valid key such as ``my--key`` is taken as stored, never sanitised.
    if not _is_memory_enabled() or key != memory_service._vault_keys(key)[0]:
        return False
    wiki_path = memory_service.get_wiki_path(scope, scope_id, key)
    index = memory_service.get_index_path(scope, scope_id)
    relative = wiki_path.relative_to(index.parent.resolve()).as_posix()
    prefix = f"- [{key}]({relative}) "
    if not expected_line.startswith(prefix):
        return False
    # A removed session directory can still have SQLite metadata. Recreate
    # the writer's lock location so a concurrent store cannot race the purge.
    wiki_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = wiki_path.with_name(f".{wiki_path.stem}.lock")
    with ExitStack() as after_unlock, lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.warning(f"Skipped expiring memory key={key}: the note is busy")
            return False

        # The index is atomically replaced. Require the same path, type and
        # timestamp that passed the retention policy, even for shared keys.
        with index.open(encoding="utf-8") as stream:
            matches = [line.rstrip("\n") for line in stream if line.startswith(prefix)]
        if matches != [expected_line]:
            return False

        # Only the scanned native copy is eligible, even if its binding changed.
        # As in forget(), blank receipts on partial failure too, outside the lock.
        after_unlock.callback(
            memory_service._blank_usage_receipts, (key, scope, scope_id, "native")
        )
        result = memory_service._forget_native_memory(key, scope, scope_id, _lock_held=True)
        return result.action == "deleted"


def _index_scope_id(scope: str, container: str, relative_path: str) -> str | None:
    """Project IDs are container names, including 'global' and 'federated'."""
    if scope == "project":
        return container
    parts = relative_path.split("/")
    if scope in ("session", "agent") and len(parts) >= 3 and parts[0] == scope:
        return parts[1]
    return None


def _find_expired_entries(index_path: Path, now: datetime) -> list[dict]:
    """Parse an index.md and return entries that have exceeded their retention."""
    expired: list[dict] = []

    try:
        content = index_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return expired

    current_scope: str | None = None

    for line in content.splitlines():
        # Detect scope section headers: ## global, ## session, etc.
        if line.startswith("## "):
            section = line[3:].strip()
            if section in ("global", "project", "session", "agent", "federated"):
                current_scope = section
            continue

        if not current_scope:
            continue

        # Parse entry: - [key](scope/key.md) — type:X tags:Y ~Ntok updated:Z
        match = parse_index_entry(line)
        if not match:
            continue

        key = match.group("key")
        relative_path = match.group("path")
        memory_type = match.group("type")
        updated_str = match.group("updated")

        # Parse updated_at timestamp
        try:
            updated_at = datetime.strptime(updated_str, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            continue

        age_days = (now - updated_at).days

        # ``user`` and ``feedback`` memory_types are curated knowledge;
        # they never expire regardless of scope.
        if memory_type in PERMANENT_MEMORY_TYPES:
            continue

        retention_days = SCOPE_RETENTION_DAYS.get(current_scope)
        if retention_days is not None and age_days > retention_days:
            expired.append(
                {
                    "key": key,
                    "scope": current_scope,
                    "scope_id": _index_scope_id(
                        current_scope, index_path.parent.parent.name, relative_path
                    ),
                    "memory_type": memory_type,
                    "index_line": line,
                }
            )

    return expired
