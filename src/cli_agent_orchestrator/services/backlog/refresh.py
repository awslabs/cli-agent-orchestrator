"""Server-only scheduling and commit fences for workplace projection."""

import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4
from weakref import WeakValueDictionary

from cli_agent_orchestrator.services.settings_service import get_event_settings
from cli_agent_orchestrator.utils.backlog_mode import attempts_active

from . import history, projector, requests, store
from .migration import connect
from .models import LOCAL_OPERATOR, Accept, Intent, Principal, Snapshot

logger = logging.getLogger(__name__)
REFRESH_SECONDS = 300
DEBOUNCE_SECONDS = 2
HEARTBEAT_MS = 3_600_000
REFRESH_WAIT_SECONDS = 5.0


class RefreshConflict(Exception):
    """A workplace refresh is in progress, or its inputs changed."""


class RegistrationConflict(Exception):
    """A workplace slug is already pinned to a different root."""


class InvalidRoot(Exception):
    """The root is not an existing absolute directory."""


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def _mirror_enabled() -> bool:
    return get_event_settings()["enabled"] is True


@dataclass(frozen=True)
class AttemptSettings:
    """The startup snapshot of the attempts mode. Edits take effect at a restart."""

    mode: str
    external_ttl_ms: int = 0
    reservation_ms: int = 900_000
    max_heavy: int = 2

    @property
    def active(self) -> bool:
        return attempts_active(self.mode)

    @property
    def writes(self) -> bool:
        return self.mode == "effective"


@dataclass(frozen=True)
class RefreshFence:
    """Revalidate the planning snapshot after acquiring the SQLite write lock."""

    workspace_revision: int
    items: dict[str, tuple[int, str | None]]

    @classmethod
    def from_snapshot(cls, snapshot: Snapshot) -> "RefreshFence":
        return cls(
            snapshot.workplace.input_revision,
            {item.item_id: (item.version, item.check_hash) for item in snapshot.items.values()},
        )

    def check(self, connection: sqlite3.Connection, slug: str) -> None:
        if store.workplace(connection, slug).input_revision != self.workspace_revision:
            raise RefreshConflict
        actual = {
            item_id: (version, check_hash)
            for item_id, version, check_hash in connection.execute(
                "SELECT item_id,version,check_hash FROM backlog_items WHERE workplace=?",
                (slug,),
            )
        }
        if actual != self.items:
            raise RefreshConflict


class RefreshCoordinator:
    def __init__(self, database: Path, attempts: AttemptSettings | None = None):
        self.database = database
        self.attempts_mode = attempts.mode if attempts is not None else "off"
        self.attempts = attempts if attempts is not None and attempts.active else None
        self.server_instance_id = str(uuid4())
        self._locks: WeakValueDictionary[str, Lock] = WeakValueDictionary()
        self._locks_guard = Lock()

    def register(
        self, slug: str, root: str, actor: Principal = LOCAL_OPERATOR
    ) -> tuple[dict, bool]:
        try:
            given = Path(root)
            if not given.is_absolute():
                raise InvalidRoot
            directory = given.resolve(strict=True)
            if not directory.is_dir():
                raise InvalidRoot
            stat_result = directory.stat()
        except (OSError, ValueError, RuntimeError) as exc:
            raise InvalidRoot from exc

        mirror = _mirror_enabled()
        with connect(self.database, "write") as connection:
            existing = connection.execute(
                "SELECT root,root_device,root_inode FROM backlog_workplaces WHERE slug=?",
                (slug,),
            ).fetchone()
            identity = (str(directory), stat_result.st_dev, stat_result.st_ino)
            if existing is not None:
                if tuple(existing) != identity:
                    raise RegistrationConflict
                return store.describe_workplace(connection, slug), False
            now = now_ms()
            connection.execute(
                """INSERT INTO backlog_workplaces (slug,root,root_device,root_inode,created_by,created_at)
                   VALUES (?,?,?,?,?,?)""",
                (slug, *identity, actor.identity, now),
            )
            history.record(
                connection,
                slug,
                now,
                "workplace_registered",
                mirror=mirror,
                actor=actor,
            )
            return store.describe_workplace(connection, slug), True

    def enqueue(self, slug: str, key: str, intent: Intent, actor: Principal) -> dict:
        mirror = _mirror_enabled()
        with connect(self.database, "write") as connection:
            store.workplace(connection, slug)
            if isinstance(intent, Accept):
                exists = connection.execute(
                    "SELECT 1 FROM backlog_items WHERE workplace=? AND item_id=?",
                    (slug, intent.item_id),
                ).fetchone()
                if exists is None:
                    raise store.NotFound
            return requests.enqueue(connection, slug, key, intent, actor, now_ms(), mirror=mirror)

    def request(self, slug: str, request_id: str) -> dict:
        with connect(self.database) as connection:
            receipt = requests.receipt(connection, slug, request_id)
            if receipt is None:
                raise store.NotFound
            return receipt

    def workplace(self, slug: str) -> dict:
        with connect(self.database) as connection:
            return store.describe_workplace(connection, slug)

    def status(self, slug: str | None = None) -> dict:
        result: dict[str, Any] = {
            "mode": "effective",
            "server_instance_id": self.server_instance_id,
        }
        if self.attempts_mode != "off":
            result["attempts"] = self.attempts_mode
        if slug is not None:
            with connect(self.database, "read") as connection:
                result |= store.workplace_status(connection, slug, now_ms())
                if self.attempts is not None:
                    result |= store.attempt_status(connection, slug)
        return result

    def list_items(self, slug: str, **filters: Any) -> dict:
        with connect(self.database, "read") as connection:
            return store.list_items(connection, slug, **filters)

    def show(self, slug: str, item_id: str) -> dict:
        with connect(self.database, "read") as connection:
            return store.show(
                connection, slug, item_id, now_ms(), attempts=self.attempts is not None
            )

    def item_attempts(self, slug: str, item_id: str, after: str | None, limit: int) -> dict:
        with connect(self.database, "read") as connection:
            return store.item_attempts(connection, slug, item_id, after, limit)

    def attempt(self, slug: str, attempt_id: str) -> dict:
        with connect(self.database, "read") as connection:
            return store.attempt(connection, slug, attempt_id)

    def item_history(self, slug: str, item_id: str, after: int, limit: int) -> dict:
        with connect(self.database, "read") as connection:
            return store.item_history(connection, slug, item_id, after, limit)

    def _refresh(self, slug: str) -> dict:
        started = time.monotonic_ns()
        refresh_id = str(uuid4())
        attempts = self.attempts
        with connect(self.database, "read") as connection:
            snapshot = store.snapshot(
                connection,
                slug,
                attempts=attempts is not None,
                apply_attempts=attempts is not None and attempts.writes,
            )
        if attempts is not None:
            snapshot.external_ttl_ms = attempts.external_ttl_ms
        fence = RefreshFence.from_snapshot(snapshot)
        sampled = now_ms()
        plan = requests.plan_requests(snapshot, sampled)
        observations = projector.prepare_facts(plan, sampled)
        mirror = _mirror_enabled()
        with connect(self.database, "write") as connection:
            now = now_ms()
            fence.check(connection, slug)
            counts, material = projector.project(
                connection,
                snapshot,
                plan,
                observations,
                now,
                mirror=mirror,
            )
            duration = (time.monotonic_ns() - started) // 1_000_000
            last = snapshot.workplace.heartbeat_at
            heartbeat = last is None or now >= last + HEARTBEAT_MS
            if material or heartbeat:
                history.record(
                    connection,
                    slug,
                    now,
                    "refresh_completed",
                    mirror=mirror,
                    refresh_id=refresh_id,
                    server_instance_id=self.server_instance_id,
                    duration_ms=duration,
                    counts=counts,
                )
            connection.execute(
                """UPDATE backlog_workplaces SET input_revision=input_revision+1,
                   refresh_id=?, computed_at=?, duration_ms=?, heartbeat_at=? WHERE slug=?""",
                (refresh_id, now, duration, now if material or heartbeat else last, slug),
            )
        if any(outcome.reason == "invalid_intent" for outcome in plan.outcomes):
            logger.warning("Backlog request rejected: invalid_intent")
        return {
            "refresh_id": refresh_id,
            "computed_at": now,
            "duration_ms": duration,
            "server_instance_id": self.server_instance_id,
        }

    def refresh(self, slug: str, *, retries: int = 1, wait: bool = True) -> dict:
        with connect(self.database) as connection:
            store.workplace(connection, slug)
        # A running or waiting caller holds a strong reference. Idle workplaces use no lock entries.
        with self._locks_guard:
            lock = self._locks.get(slug)
            if lock is None:
                lock = Lock()
                self._locks[slug] = lock
        if not lock.acquire(timeout=REFRESH_WAIT_SECONDS if wait else 0):
            raise RefreshConflict
        try:
            for attempt in range(retries + 1):
                try:
                    return self._refresh(slug)
                except RefreshConflict:
                    if attempt == retries:
                        raise
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower():
                        raise
                    if attempt == retries:
                        raise RefreshConflict from exc
        finally:
            lock.release()
        raise RuntimeError("refresh had no attempts")

    def reproject_without_attempts(self) -> list[str]:
        """Re-project left-over attempt states with slice 1 rules before serving (attempts off)."""
        if self.attempts is not None:
            return []
        with connect(self.database) as connection:
            slugs = [
                row[0]
                for row in connection.execute("""SELECT DISTINCT workplace FROM backlog_projection
                       WHERE state='working' OR rule GLOB 'attempt_*' ORDER BY workplace""")
            ]
        for slug in slugs:
            self.refresh(slug)
        return slugs

    def refresh_due(self, workplaces: list[str] | None = None) -> list[dict]:
        if workplaces is None:
            with connect(self.database) as connection:
                workplaces = [
                    row[0]
                    for row in connection.execute(
                        "SELECT slug FROM backlog_workplaces ORDER BY slug"
                    )
                ]
        receipts = []
        for slug in workplaces:
            try:
                receipts.append(self.refresh(slug, retries=0, wait=False))
            except RefreshConflict:
                continue
            except Exception as exc:
                logger.warning("Backlog refresh failed (%s)", type(exc).__name__)
        return receipts


class RefreshLoop:
    """Coalesce requests and refresh all workplaces on the periodic deadline."""

    def __init__(self, coordinator: RefreshCoordinator):
        self.coordinator = coordinator
        self._wake = asyncio.Event()
        self._due: dict[str, float] = {}
        self._stopped = False

    def request(self, slug: str) -> None:
        self._due.setdefault(slug, time.monotonic() + DEBOUNCE_SECONDS)
        self._wake.set()

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()

    async def _refresh_due(self, workplaces: list[str] | None = None) -> None:
        try:
            await asyncio.to_thread(self.coordinator.refresh_due, workplaces)
        except sqlite3.Error as exc:
            logger.warning("Backlog scheduler could not read workplaces (%s)", type(exc).__name__)

    async def run(self) -> None:
        next_timer = time.monotonic()
        while not self._stopped:
            now = time.monotonic()
            due = [slug for slug, deadline in self._due.items() if deadline <= now]
            if now >= next_timer:
                self._due.clear()
                await self._refresh_due()
                next_timer = now + REFRESH_SECONDS
                continue
            if due:
                for slug in due:
                    self._due.pop(slug)
                await self._refresh_due(due)
                continue
            next_due = min(self._due.values(), default=next_timer)
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=min(next_timer, next_due) - now)
            except TimeoutError:
                pass
