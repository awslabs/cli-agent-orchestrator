"""Server-only scheduling and commit fences for workplace projection."""

import asyncio
import hashlib
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Literal
from uuid import uuid4
from weakref import WeakValueDictionary

from cli_agent_orchestrator.services.done_checks import git as git_facts
from cli_agent_orchestrator.services.settings_service import get_event_settings
from cli_agent_orchestrator.utils.backlog_mode import attempts_active

from . import conductor, history, overview, person_rows, projector, requests, store, tasks, wakes
from .migration import connect
from .models import (
    CONDUCTOR_KINDS,
    LOCAL_OPERATOR,
    WORKER_KINDS,
    Accept,
    Add,
    BindConductor,
    ClearConductor,
    ConductorBody,
    Intent,
    Principal,
    Projection,
    Snapshot,
    Start,
    agent_principal,
)

logger = logging.getLogger(__name__)
REFRESH_SECONDS = 300
DEBOUNCE_SECONDS = 2
HEARTBEAT_MS = 3_600_000
REFRESH_WAIT_SECONDS = 5.0
GUARD_WAIT_SECONDS = 10.0
_BUSY = {"items": [], "reason": "busy"}


class RefreshConflict(Exception):
    """A workplace refresh is in progress, or its inputs changed."""


class RegistrationConflict(Exception):
    """A workplace slug is already pinned to a different root."""


class InvalidRoot(Exception):
    """The root is not an existing absolute directory."""


class Forbidden(Exception):
    """The caller may not make this request. Nothing was written."""


_ACTIVE_LOOPS: list["RefreshLoop"] = []


def active_loop() -> "RefreshLoop | None":
    return _ACTIVE_LOOPS[-1] if _ACTIVE_LOOPS else None


def hint() -> None:
    """Ask for a debounced refresh of every workplace. Best effort: never raises.

    Task assignment and teardown call it, so an attempt reaches active, delivered or closed
    without waiting for the periodic timer, which stays the guarantee.
    """
    loop = active_loop()
    # Only task attempts need the hint. With attempts off or invalid, the backlog refreshes as
    # slice 2a does: on its timer and on its own requests.
    if loop is None or loop.coordinator.attempts is None:
        return
    try:
        loop.request_all()
    except Exception as exc:
        logger.debug("Backlog refresh hint dropped (%s)", type(exc).__name__)


def _intent_kind(intent: str) -> object:
    try:
        data = json.loads(intent)
    except ValueError:
        return None
    return data.get("kind") if isinstance(data, dict) else None


def _bind_receipt(receipt: dict) -> dict:
    """An applied bind reports `unchanged`; a same-launch one is stored with that reason."""
    if receipt["status"] != "applied":
        return receipt
    if receipt["reason"] == "unchanged":
        return receipt | {"reason": None, "unchanged": True}
    return receipt | {"unchanged": False}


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
    # 2c: agent principals on requests. Only ever true with attempts effective (local).
    agents: bool = False

    @property
    def active(self) -> bool:
        return attempts_active(self.mode)

    @property
    def writes(self) -> bool:
        return self.mode == "effective"

    @property
    def agents_active(self) -> bool:
        """2c's one gate for agent principals: the flag, and attempts writable here."""
        return self.writes and self.agents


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
    def __init__(
        self,
        database: Path,
        attempts: AttemptSettings | None = None,
        wake: wakes.WakeSettings | None = None,
    ):
        self.database = database
        self.attempts_mode = attempts.mode if attempts is not None else "off"
        self.attempts = attempts if attempts is not None and attempts.active else None
        # Slice 3: wakes need writable attempts; `wakes_mode` already says so, and this keeps it.
        self.wake_settings = wake if wake is not None else wakes.WakeSettings("off")
        self.wakes = (
            wake
            if wake is not None
            and wake.active
            and self.attempts is not None
            and self.attempts.writes
            else None
        )
        self.server_instance_id = str(uuid4())
        self._locks: WeakValueDictionary[str, Lock] = WeakValueDictionary()
        self._locks_guard = Lock()
        # Per-attempt guards: one writer, so an in-process guard covers a start in progress.
        self._guards: dict[str, Lock] = {}
        self._guards_lock = Lock()
        self._committed: dict[str, int] = {}
        # Per workplace, by item key: each open item's git reason codes as last logged, in memory.
        self._git_unknown: dict[str, dict[str, frozenset[str]]] = {}
        # Test-only pause points (spec §6): before the write transaction of a refresh,
        # between start's pre-pass and its reservation, and after the reservation commits.
        self.pause_before_write: Callable[[str], None] | None = None
        self.pause_before_reserve: Callable[[str], None] | None = None
        self.pause_after_reserve: Callable[[str], None] | None = None
        self.pause_before_guard_wait: Callable[[str], None] | None = None
        self.pause_after_unlock: Callable[[str], None] | None = None
        # Slice 3: after a refresh commits and before its wake pass, under the workplace lock.
        self.pause_before_wake: Callable[[str], None] | None = None
        # Slice 3 (3c): per workplace, the bound conductor's claims since this server started.
        self._hook_calls: dict[str, dict[str, Any]] = {}
        self._hook_calls_guard = Lock()
        # Slice 3 (3b): the wakes whose message this server is storing now.
        self._sending: set[str] = set()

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

    def agent_actor(self, slug: str, caller_id: str, intent: Intent) -> Principal:
        """Resolve an agent's principal and role on the server (2c, §2.6). Writes nothing.

        Advisory: this keeps an honest agent on a wrong plan from undoing the operator's
        blockers. It is not a defence against impersonation, which waits for #1674.
        """
        if intent.kind not in CONDUCTOR_KINDS or (isinstance(intent, Add) and intent.source_key):
            raise Forbidden("advisory local operator required")
        with connect(self.database) as connection:
            store.workplace(connection, slug)
            if not caller_id or not conductor.terminal_exists(connection, caller_id):
                raise Forbidden("conductor or its worker required")
            launch = conductor.newest_open_launch(connection, caller_id)
            bound = conductor.live_binding(connection, slug)
            if launch is None or bound is None:
                raise Forbidden("conductor or its worker required")
            if launch == bound:
                return agent_principal(launch)
            if not conductor.descends(connection, launch, bound):
                raise Forbidden("conductor or its worker required")
        if intent.kind not in WORKER_KINDS:
            raise Forbidden("kind not allowed for a worker")
        return agent_principal(launch)

    def request(self, slug: str, request_id: str) -> dict:
        with connect(self.database) as connection:
            receipt = requests.receipt(connection, slug, request_id)
            if receipt is None:
                raise store.NotFound
            if self.attempts is not None and receipt["status"] == "applied":
                (intent,) = connection.execute(
                    "SELECT intent FROM backlog_requests WHERE workplace=? AND request_id=?",
                    (slug, request_id),
                ).fetchone()
                if _intent_kind(intent) == "bind_conductor":
                    return _bind_receipt(receipt)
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
        if self.attempts is not None and self.attempts.agents_active:
            # 2c: the MCP tools file agent requests only where caller_id is honoured.
            result["agents"] = "effective"
        if self.wake_settings.mode != "off":
            # Slice 3: any mode but off is reported, invalid_settings and unavailable included.
            result["wake"] = self.wake_settings.mode
            if self.wake_settings.reason is not None:
                result["wake_reason"] = self.wake_settings.reason
        if slug is not None:
            with connect(self.database, "read") as connection:
                now = now_ms()
                result |= store.workplace_status(connection, slug, now)
                if self.attempts is not None:
                    result |= store.attempt_status(connection, slug)
                if self.wakes is not None:
                    # Per workplace, `wake` is the detail; it carries the mode as `wake.mode`.
                    result["wake"] = wakes.workplace_status(connection, slug, self.wakes, now)
                    if result["wake"]["conductor_gate"] != "live":
                        result["wake"]["conductor_action"] = conductor.bind_command(slug)
                    calls = self._hook_calls.get(slug)
                    # In a dry run it appears with the first call: the hook is optional there.
                    if calls is not None or not self.wakes.simulated:
                        result["wake"]["hook"] = calls or {
                            "last_call_at": None,
                            "last_result": None,
                            "calls_since_start": 0,
                        }
        return result

    def github(self, slug: str) -> dict:
        with connect(self.database, "read") as connection:
            return store.github(connection, slug, now_ms())

    def list_items(self, slug: str, **filters: Any) -> dict:
        with connect(self.database, "read") as connection:
            page = store.list_items(connection, slug, **filters)
            if self.wakes is not None:
                late = wakes.late_items(connection, slug, self.wakes)
                for item in page["items"]:
                    item["late"] = late.get(item["item_id"])
            return page

    def workplaces(self) -> dict:
        return {"workplaces": [{"slug": slug} for slug in self._slugs()]}

    def overview(self, slug: str, *, reader: Principal | None = LOCAL_OPERATOR) -> dict:
        """Every open item and the last ones done, from one read transaction. Writes nothing."""
        with connect(self.database, "read") as connection:
            body = overview.read(
                connection,
                slug,
                now_ms(),
                attempts=self.attempts is not None,
                settings=self.wakes,
                reader=reader,
            )
            if self.wakes is not None:
                late = wakes.late_items(connection, slug, self.wakes)
                for item in body["open"]:
                    item["late"] = late.get(item["item_id"])
            return body

    def show(self, slug: str, item_id: str) -> dict:
        with connect(self.database, "read") as connection:
            body = store.show(
                connection, slug, item_id, now_ms(), attempts=self.attempts is not None
            )
            if self.wakes is not None:
                body["wake"] = wakes.item_wake(
                    connection, slug, item_id, body["episode_id"], self.wakes
                )
                body["late"] = wakes.late_items(connection, slug, self.wakes).get(item_id)
            return body

    def wake_preview(self, slug: str) -> dict:
        """Slice 3: the preview, in a read transaction. It writes nothing."""
        assert self.wakes is not None and self.attempts is not None
        with connect(self.database, "read") as connection:
            return wakes.preview(connection, slug, self.wakes, self.attempts.max_heavy, now_ms())

    def wake_claim(self, slug: str, key: str, caller_id: str) -> dict:
        """Slice 3 (3c): ready work for the bound conductor's Stop hook. It never raises.

        Anyone else is answered from a plain read, with no lock, no write and no count.
        """
        assert self.wakes is not None
        body: dict[str, Any] = {"items": []}
        known = False
        try:
            with connect(self.database, "read", timeout=wakes.CLAIM_WAIT_SECONDS) as connection:
                if wakes.claimant(connection, slug, caller_id) is None:
                    return body
                known = True
                stored = None if self.wakes.simulated else wakes.replay(connection, slug, key)
            if self.wakes.simulated:
                result, body = "dry_run", {"items": [], "mode": "dry_run"}
            elif stored is not None:
                result, body = "replay", stored
            else:
                result, body = self._claim(slug, key, caller_id)
        except Exception as exc:
            busy = isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower()
            logger.warning("Backlog wake claim failed (%s)", type(exc).__name__)
            result = "busy" if busy else "error"
            body = {"items": [], "reason": result}
        if known:
            with self._hook_calls_guard:
                before = self._hook_calls.get(slug, {"calls_since_start": 0})
                self._hook_calls[slug] = {
                    "last_call_at": now_ms(),
                    "last_result": result,
                    "calls_since_start": before["calls_since_start"] + 1,
                }
        return body

    def _claim(self, slug: str, key: str, caller_id: str) -> tuple[str, dict]:
        assert self.wakes is not None and self.attempts is not None
        lock = self._lock(slug)
        # A refresh may hold it for long, and the hook has 3 s. It asks again after the next turn.
        if not lock.acquire(timeout=wakes.CLAIM_WAIT_SECONDS):
            return "busy", _BUSY
        try:
            if self.wakes.sends and not wakes.make_way(
                self.database,
                slug,
                self.wakes,
                caller_id=caller_id,
                max_heavy=self.attempts.max_heavy,
                sending=self._sending,
                now=now_ms(),
            ):
                return "busy", _BUSY
            return wakes.claim(
                self.database,
                slug,
                self.wakes,
                caller_id=caller_id,
                key=key,
                max_heavy=self.attempts.max_heavy,
                server_instance_id=self.server_instance_id,
                mirror=_mirror_enabled(),
                clock=now_ms,
                sending=self._sending,
            )
        finally:
            lock.release()

    def wake_withdraw(self, slug: str) -> dict:
        """Slice 3 (3b): the operator takes a waiting message back."""
        lock = self._lock(slug)
        if not lock.acquire(timeout=REFRESH_WAIT_SECONDS):
            raise RefreshConflict
        try:
            return wakes.withdraw(self.database, slug, self._sending, now_ms(), _mirror_enabled())
        finally:
            lock.release()

    def wake_ledger(self, slug: str, after: int | None, limit: int) -> dict:
        with connect(self.database, "read") as connection:
            return wakes.ledger(connection, slug, after, limit)

    def needs_you(self, slug: str, *, user_holds: bool = False) -> dict:
        """Slice 3 (3a-2): what waits for a person here, in a read transaction. Writes nothing."""
        assert self.wakes is not None
        with connect(self.database, "read") as connection:
            if user_holds:
                return {
                    "user_holds": True,
                    "items": person_rows.active_user_holds(connection, slug),
                }
            return {"items": person_rows.rows(connection, slug, self.wakes)}

    def shared_needs_you(self) -> list[dict]:
        """Slice 3 (3d): every workplace's rows for the shared ``GET /needs-you``. Writes nothing.

        One short read transaction per workplace, so a writer never waits for all of them.
        """
        return [
            person_rows.shared(row)
            for slug in self._slugs()
            for row in self.needs_you(slug)["items"]
        ]

    def _slugs(self) -> list[str]:
        with connect(self.database) as connection:
            return [
                row[0]
                for row in connection.execute("SELECT slug FROM backlog_workplaces ORDER BY slug")
            ]

    def item_attempts(self, slug: str, item_id: str, after: str | None, limit: int) -> dict:
        with connect(self.database, "read") as connection:
            return store.item_attempts(connection, slug, item_id, after, limit)

    def attempt(self, slug: str, attempt_id: str) -> dict:
        with connect(self.database, "read") as connection:
            return store.attempt(connection, slug, attempt_id)

    def item_history(self, slug: str, item_id: str, after: int, limit: int) -> dict:
        with connect(self.database, "read") as connection:
            return store.item_history(connection, slug, item_id, after, limit)

    def _refresh(self, slug: str, git_budget: git_facts.GitBudget) -> dict:
        started = time.monotonic_ns()
        refresh_id = str(uuid4())
        attempts = self.attempts
        with connect(self.database, "read") as connection:
            snapshot = store.snapshot(
                connection,
                slug,
                attempts=attempts is not None,
                apply_attempts=attempts is not None and attempts.writes,
                agents=attempts is not None and attempts.agents_active,
            )
        if attempts is not None:
            snapshot.external_ttl_ms = attempts.external_ttl_ms
        fence = RefreshFence.from_snapshot(snapshot)
        sampled = now_ms()
        plan = requests.plan_requests(snapshot, sampled, operator_user_holds=self.wakes is not None)
        observations, git_unknown = projector.prepare_facts(plan, sampled, git_budget)
        mirror = _mirror_enabled()
        if self.pause_before_write is not None:
            self.pause_before_write(slug)
        with connect(self.database, "write") as connection:
            now = now_ms()
            fence.check(connection, slug)
            prior_binding = (
                conductor.binding_row(connection, slug) if self.wakes is not None else None
            )
            counts, material = projector.project(
                connection,
                snapshot,
                plan,
                observations,
                now,
                mirror=mirror,
            )
            binding = conductor.binding_row(connection, slug) if prior_binding is not None else None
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
            self._committed[slug] = store.workplace(connection, slug).input_revision
        # After the commit, so an attempt that is retried or gives up logs nothing.
        if (
            prior_binding is not None
            and binding is not None
            and prior_binding["launch_id"] == binding["launch_id"]
            and prior_binding["observed"] != binding["observed"]
            and binding["observed"] in conductor.LOST_STATES
        ):
            logger.warning(
                "Backlog conductor needs rebinding: workplace=%s state=%s",
                slug,
                binding["observed"],
            )
        self._log_git_unknown(slug, git_unknown)
        if any(outcome.reason == "invalid_intent" for outcome in plan.outcomes):
            logger.warning("Backlog request rejected: invalid_intent")
        return {
            "refresh_id": refresh_id,
            "computed_at": now,
            "duration_ms": duration,
            "server_instance_id": self.server_instance_id,
        }

    def _log_git_unknown(self, slug: str, found: dict[str, set[str] | None]) -> None:
        """Warn when an item's set of git reason codes changes. Call under the workplace lock.

        An item read with no code is forgotten, so the same failure is logged again later. One
        that wasn't read keeps its codes, and one that is gone or final is dropped.
        """
        logged = self._git_unknown.get(slug, {})
        current: dict[str, frozenset[str]] = {}
        for key, reasons in found.items():
            before = logged.get(key)
            codes = before if reasons is None else frozenset(reasons)
            if not codes:
                continue
            current[key] = codes
            if codes != before:
                logger.warning(
                    "Backlog git check unknown: workplace=%s item=%s reason=%s",
                    slug,
                    key,
                    ",".join(sorted(codes)),
                )
        self._git_unknown[slug] = current

    def _lock(self, slug: str) -> Lock:
        # A running or waiting caller holds a strong reference. Idle workplaces use no lock entries.
        with self._locks_guard:
            lock = self._locks.get(slug)
            if lock is None:
                lock = Lock()
                self._locks[slug] = lock
        return lock

    def refresh(self, slug: str, *, retries: int = 1, wait: bool = True) -> dict:
        with connect(self.database) as connection:
            store.workplace(connection, slug)
        lock = self._lock(slug)
        if not lock.acquire(timeout=REFRESH_WAIT_SECONDS if wait else 0):
            raise RefreshConflict
        outgoing = None
        try:
            # One git budget for the whole call, so a retry can't hold the lock for a second one.
            git_budget = git_facts.GitBudget(git_facts.GIT_REFRESH_BUDGET_SECONDS)
            for attempt in range(retries + 1):
                try:
                    receipt = self._refresh(slug, git_budget)
                except RefreshConflict:
                    if attempt == retries:
                        raise
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower():
                        raise
                    if attempt == retries:
                        raise RefreshConflict from exc
                else:
                    outgoing = self._wake_pass(slug, receipt)
                    return receipt
        finally:
            lock.release()
            if outgoing is not None:
                self._send(slug, outgoing)
        raise RuntimeError("refresh had no attempts")

    def _send(self, slug: str, outgoing: wakes.Send) -> None:
        """Slice 3 (3b): store the pass's message, after the lock: the inbox has its own session."""
        try:
            wakes.send(self.database, slug, outgoing, mirror=_mirror_enabled(), clock=now_ms)
        finally:
            self._sending.discard(outgoing.wake_id)

    def _wake_pass(self, slug: str, receipt: dict) -> wakes.Send | None:
        """Slice 3: the wake pass after a refresh, still under its lock. Never after start's
        pre-pass, which calls `_refresh` directly. Its own failures never fail the refresh."""
        if self.wakes is None or self.attempts is None:
            return None
        if self.pause_before_wake is not None:
            self.pause_before_wake(slug)
        outgoing = wakes.after_refresh(
            self.database,
            slug,
            self.wakes,
            refresh_id=receipt["refresh_id"],
            committed=self._committed.get(slug),
            max_heavy=self.attempts.max_heavy,
            server_instance_id=self.server_instance_id,
            mirror=_mirror_enabled(),
            now=now_ms(),
            sending=self._sending,
        )
        if outgoing is not None:
            self._sending.add(outgoing.wake_id)
        return outgoing

    # ------------------------------------------------------------- conductor binding (2b)

    def conductor(self, slug: str) -> dict:
        with connect(self.database, "read") as connection:
            record = store.workplace(connection, slug)
            return conductor.describe(connection, slug, record.root)

    def candidates(self, slug: str) -> dict:
        with connect(self.database, "read") as connection:
            record = store.workplace(connection, slug)
            return conductor.candidates(connection, record.root)

    def bind(self, slug: str, key: str, body: ConductorBody) -> tuple[int, dict]:
        """Resolve the launch on the server, then append a bind request. 409s write nothing."""
        mirror = _mirror_enabled()
        with connect(self.database, "write") as connection:
            store.workplace(connection, slug)
            request_id = requests.request_id_for(slug, key)
            stored = connection.execute(
                """SELECT intent, actor, trust, channel FROM backlog_requests
                   WHERE workplace=? AND request_id=?""",
                (slug, request_id),
            ).fetchone()
            if stored is not None:
                # A replay answers from the recorded bind, never from a fresh resolution.
                return 200, self._bind_replay(connection, slug, request_id, stored, body)
            if body.terminal_id is not None:
                entry = conductor.resolve_terminal(connection, body.terminal_id)
                if entry is None:
                    return 409, {
                        "reason": "no_live_launch",
                        "detail": f"terminal {body.terminal_id} has no live launch",
                        "terminal_id": body.terminal_id,
                    }
                selector: Literal["session", "terminal_id"] = "terminal_id"
                session = entry["session"]
            else:
                assert body.session is not None
                found = conductor.resolve_session(connection, body.session)
                if "candidate" not in found:
                    return 409, {key: found[key] for key in found if key != "candidate"}
                entry, session, selector = found["candidate"], found["session"], "session"
            intent = BindConductor(
                terminal_id=entry["terminal_id"], launch_id=entry["launch_id"], selector=selector
            )
            receipt = requests.enqueue(
                connection, slug, key, intent, LOCAL_OPERATOR, now_ms(), mirror=mirror
            )
        return 200, receipt | {"resolved": conductor.resolved(entry, session)}

    @staticmethod
    def _bind_replay(
        connection: sqlite3.Connection,
        slug: str,
        request_id: str,
        stored: sqlite3.Row,
        body: ConductorBody,
    ) -> dict:
        try:
            intent = BindConductor.model_validate(json.loads(stored["intent"]))
        except ValueError:
            raise requests.RequestConflict from None
        principal = (LOCAL_OPERATOR.identity, LOCAL_OPERATOR.trust, LOCAL_OPERATOR.channel)
        if (stored["actor"], stored["trust"], stored["channel"]) != principal:
            raise requests.RequestConflict
        launch = conductor.launch_row(connection, intent.launch_id)
        terminal = connection.execute(
            "SELECT * FROM terminals WHERE id=?", (intent.terminal_id,)
        ).fetchone()
        session = (
            terminal["tmux_session"]
            if terminal is not None
            else launch["session_name"] if launch is not None else None
        )
        if body.terminal_id is not None:
            same = intent.selector == "terminal_id" and intent.terminal_id == body.terminal_id
        else:
            names = {body.session, conductor.SESSION_PREFIX + str(body.session)}
            same = intent.selector == "session" and session in names
        if not same:
            raise requests.RequestConflict
        receipt = requests.receipt(connection, slug, request_id)
        assert receipt is not None
        entry = {
            "terminal_id": intent.terminal_id,
            "agent_profile": terminal["agent_profile"] if terminal is not None else None,
            "working_directory": terminal["working_directory"] if terminal is not None else None,
            "started_at": conductor.iso(launch["created_at"]) if launch is not None else None,
        }
        return _bind_receipt(receipt) | {"resolved": conductor.resolved(entry, session)}

    def clear(self, slug: str, key: str) -> dict:
        return self.enqueue(slug, key, ClearConductor(), LOCAL_OPERATOR)

    # ------------------------------------------------------------- start (2b)

    def _caller_launch(self, connection: sqlite3.Connection, caller_id: str) -> int:
        if not conductor.terminal_exists(connection, caller_id):
            raise Forbidden("conductor required")
        launch = conductor.newest_open_launch(connection, caller_id)
        if launch is None:
            raise Forbidden("conductor required")
        return launch

    def start(
        self, slug: str, item_id: str, key: str, expected_output: str, caller_id: str
    ) -> tuple[int, dict]:
        """Reserve an attempt for the bound conductor, then create and link its task (§2.1)."""
        assert self.attempts is not None
        brief = hashlib.sha256(expected_output.encode()).hexdigest()
        intent = Start(item_id=item_id, expected_output_sha256=brief)
        with connect(self.database) as connection:
            store.workplace(connection, slug)
            launch = self._caller_launch(connection, caller_id)
        principal = agent_principal(launch)
        request_id, fingerprint = requests.identity(slug, key, intent)
        lock = self._lock(slug)
        if not lock.acquire(timeout=REFRESH_WAIT_SECONDS):
            return 409, {"reason": "busy", "detail": "backlog busy, retry"}
        guard: Lock | None = None
        try:
            with connect(self.database) as connection:
                existing = requests.recorded(connection, slug, request_id)
                if existing is None:
                    binding = conductor.binding_row(connection, slug)
                    if binding is None or binding["launch_id"] != launch:
                        raise Forbidden("conductor required")
            if existing is not None:
                if existing != (
                    fingerprint,
                    principal.identity,
                    principal.trust,
                    principal.channel,
                ):
                    raise requests.RequestConflict
            else:
                result = self._reserve_with_prepass(slug, request_id, intent, principal, launch)
                if result[0] != 201:
                    return result
                guard = Lock()
                guard.acquire()
                with self._guards_lock:
                    self._guards[request_id] = guard
        finally:
            lock.release()
            if guard is not None and self.pause_after_unlock is not None:
                self.pause_after_unlock(request_id)
        if guard is None:
            return self._replay(slug, request_id, item_id, expected_output, caller_id)
        try:
            if self.pause_after_reserve is not None:
                self.pause_after_reserve(request_id)
            return self._create_and_link(slug, request_id, expected_output, caller_id, 201)
        finally:
            self._drop_guard(request_id, guard)

    def _drop_guard(self, attempt_id: str, guard: Lock) -> None:
        with self._guards_lock:
            if self._guards.get(attempt_id) is guard:
                del self._guards[attempt_id]
        guard.release()

    def _reserve_with_prepass(
        self, slug: str, request_id: str, intent: Start, principal: Principal, launch: int
    ) -> tuple[int, dict]:
        # One git budget for both rounds, as in refresh().
        git_budget = git_facts.GitBudget(git_facts.GIT_REFRESH_BUDGET_SECONDS)
        for round_ in range(2):
            try:
                # The pre-pass, under the lock this request already holds: never refresh().
                self._refresh(slug, git_budget)
                if self.pause_before_reserve is not None:
                    self.pause_before_reserve(slug)
                return self._reserve(slug, request_id, intent, principal, launch)
            except RefreshConflict:
                pass
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower():
                    raise
        return 409, {"reason": "busy", "detail": "backlog busy, retry"}

    def _reserve(
        self, slug: str, request_id: str, intent: Start, principal: Principal, launch: int
    ) -> tuple[int, dict]:
        """Transaction 1: the fence, the domain checks, then the attempt and its projection."""
        assert self.attempts is not None
        mirror = _mirror_enabled()
        with connect(self.database, "write") as connection:
            now = now_ms()
            record = store.workplace(connection, slug)
            if record.input_revision != self._committed.get(slug):
                raise RefreshConflict
            row = connection.execute(
                "SELECT * FROM backlog_items WHERE workplace=? AND item_id=?",
                (slug, intent.item_id),
            ).fetchone()
            if row is None:
                raise store.NotFound
            item = store.item_from_row(row)
            prior_row = connection.execute(
                "SELECT * FROM backlog_projection WHERE workplace=? AND item_id=?",
                (slug, item.item_id),
            ).fetchone()
            prior = store.projection_from_row(prior_row) if prior_row is not None else None
            live = connection.execute(
                """SELECT attempt_id, status, task_id FROM backlog_attempts
                   WHERE workplace=? AND item_id=? AND closed_at IS NULL""",
                (slug, item.item_id),
            ).fetchone()
            check = tasks.derived_check(item.check)
            binding = conductor.binding_row(connection, slug)
            reason, extra = None, {}
            if binding is None or binding["launch_id"] != launch or binding["observed"] != "live":
                # First: a conductor replaced by the pre-pass learns nothing about the item.
                reason = "conductor_changed"
            elif live is not None:
                # The caller is the bound conductor: let a client whose response was lost recover.
                reason, extra = "attempt_live", {"attempt": dict(live)}
            elif prior is None or (prior.state, prior.rule) != ("ready", "eligible"):
                reason = "item_not_ready"
            elif check is None:
                reason = "no_worker_check"
            elif item.weight == "heavy" and self._heavy_live(connection, slug) >= (
                self.attempts.max_heavy
            ):
                reason = "heavy_capacity"
            requests.record_request(connection, slug, request_id, intent, principal, now)
            connection.execute(
                """INSERT INTO backlog_request_outcomes
                   (workplace,request_id,status,reason,item_id,applied_at) VALUES (?,?,?,?,?,?)""",
                (slug, request_id, "rejected" if reason else "applied", reason, item.item_id, now),
            )
            status = "rejected" if reason else "applied"
            history.record(
                connection,
                slug,
                now,
                "request_" + status,
                item_id=item.item_id,
                actor=principal,
                mirror=mirror,
                request_id=request_id,
                request_kind="start",
                outcome=status,
                **({"reason": reason} if reason else {}),
            )
            if reason is not None:
                return 409, {
                    "reason": reason,
                    "detail": "start refused",
                    "request_id": request_id,
                    **extra,
                }
            assert prior is not None
            reserved_until = now + self.attempts.reservation_ms
            connection.execute(
                """INSERT INTO backlog_attempts
                   (workplace,attempt_id,item_id,request_id,kind,status,opened_by,weight,actor,
                    trust,task_check_hash,conductor_launch_id,opened_at,reserved_until,
                    ready_since_at_open,episode_id_at_open,version)
                   VALUES (?,?,?,?,'task','reserved','start',?,?,?,?,?,?,?,?,?,1)""",
                (
                    slug,
                    request_id,
                    item.item_id,
                    request_id,
                    item.weight,
                    principal.identity,
                    principal.trust,
                    tasks.check_hash(check),
                    launch,
                    now,
                    reserved_until,
                    prior.ready_since,
                    prior.episode_id,
                ),
            )
            # The same projection the projector would write, so a list never offers it again.
            projector.save_projection(
                connection,
                slug,
                item,
                Projection(
                    "working",
                    "attempt_reserved",
                    check_result=prior.check_result,
                    check_event_id=prior.check_event_id,
                ),
                now,
            )
            history.record(
                connection,
                slug,
                now,
                "state_changed",
                item_id=item.item_id,
                mirror=mirror,
                previous=prior.state,
                state="working",
                rule="attempt_reserved",
            )
            history.record(
                connection,
                slug,
                now,
                "attempt_reserved",
                item_id=item.item_id,
                mirror=mirror,
                attempt_id=request_id,
                request_id=request_id,
                reserved_until=reserved_until,
                ready_since=prior.ready_since,
                episode_id=prior.episode_id,
            )
        return 201, {}

    def _heavy_live(self, connection: sqlite3.Connection, slug: str) -> int:
        (count,) = connection.execute(
            """SELECT COUNT(*) FROM backlog_attempts
               WHERE workplace=? AND closed_at IS NULL AND weight='heavy'""",
            (slug,),
        ).fetchone()
        return int(count)

    def _create_and_link(
        self, slug: str, attempt_id: str, expected_output: str, caller_id: str, code: int
    ) -> tuple[int, dict]:
        """Steps 5 and 6: the task through the task service, outside the workplace lock."""
        from cli_agent_orchestrator.services import task_service

        with connect(self.database) as connection:
            row = self._attempt_row(connection, slug, attempt_id)
            record = store.workplace(connection, slug)
            item = store.item_from_row(
                connection.execute(
                    "SELECT * FROM backlog_items WHERE workplace=? AND item_id=?",
                    (slug, row["item_id"]),
                ).fetchone()
            )
        if row["task_id"] is not None or row["closed_at"] is not None:
            return self._start_result(row, code)
        try:
            task = task_service.create(
                item.title, expected_output, actor=caller_id, working_directory=record.root
            )
            task_service.approve(task["id"], actor=caller_id, check=tasks.derived_check(item.check))
        except Exception as exc:
            logger.warning("Backlog start task creation refused (%s)", type(exc).__name__)
            self._close_refused(slug, attempt_id)
            return 409, {
                "reason": "task_refused",
                "detail": "task refused",
                "request_id": attempt_id,
            }
        mirror = _mirror_enabled()
        with connect(self.database, "write") as connection:
            now = now_ms()
            row = self._attempt_row(connection, slug, attempt_id)
            if row["status"] == "reserved" and row["task_id"] is None and row["closed_at"] is None:
                connection.execute(
                    """UPDATE backlog_attempts SET task_id=?, version=version+1
                       WHERE workplace=? AND attempt_id=?""",
                    (task["id"], slug, attempt_id),
                )
                connection.execute(
                    "UPDATE backlog_workplaces SET input_revision=input_revision+1 WHERE slug=?",
                    (slug,),
                )
                history.record(
                    connection,
                    slug,
                    now,
                    "attempt_linked",
                    item_id=row["item_id"],
                    mirror=mirror,
                    attempt_id=attempt_id,
                    task_id=task["id"],
                )
            row = self._attempt_row(connection, slug, attempt_id)
        return self._start_result(row, code)

    def _attempt_row(self, connection: sqlite3.Connection, slug: str, attempt_id: str):
        row = connection.execute(
            "SELECT * FROM backlog_attempts WHERE workplace=? AND attempt_id=?",
            (slug, attempt_id),
        ).fetchone()
        if row is None:
            raise store.NotFound
        return row

    @classmethod
    def _start_result(cls, row: sqlite3.Row, code: int) -> tuple[int, dict]:
        """A start whose attempt closed before it had a task is a refusal, never a success."""
        if row["closed_at"] is not None and row["task_id"] is None:
            return 409, {
                "reason": row["close_reason"],
                "detail": "start refused: the attempt was closed before it had a task",
                "request_id": row["request_id"],
            }
        return code, cls._start_body(row)

    @staticmethod
    def _start_body(row: sqlite3.Row) -> dict:
        body = {
            "attempt_id": row["attempt_id"],
            "request_id": row["request_id"],
            "task_id": row["task_id"],
            "status": row["status"],
            "reserved_until": row["reserved_until"],
        }
        if row["status"] == "reserved" and row["task_id"] is not None:
            body["next"] = f"assign(task_id={row['task_id']})"
        return body

    def _close_refused(self, slug: str, attempt_id: str) -> None:
        mirror = _mirror_enabled()
        with connect(self.database, "write") as connection:
            now = now_ms()
            row = self._attempt_row(connection, slug, attempt_id)
            if row["closed_at"] is None:
                connection.execute(
                    """UPDATE backlog_attempts SET status='closed', closed_at=?,
                       close_reason='task_refused', version=version+1
                       WHERE workplace=? AND attempt_id=?""",
                    (now, slug, attempt_id),
                )
                connection.execute(
                    "UPDATE backlog_workplaces SET input_revision=input_revision+1 WHERE slug=?",
                    (slug,),
                )
                history.record(
                    connection,
                    slug,
                    now,
                    "attempt_closed",
                    item_id=row["item_id"],
                    mirror=mirror,
                    attempt_id=attempt_id,
                    close_reason="task_refused",
                    duration_ms=max(0, now - row["opened_at"]),
                )
        try:
            self.refresh(slug)
        except Exception as exc:
            logger.warning("Backlog refresh after a refused start failed (%s)", type(exc).__name__)

    def _replay(
        self, slug: str, request_id: str, item_id: str, expected_output: str, caller_id: str
    ) -> tuple[int, dict]:
        """A same-key replay: no pre-pass and no fence; wait for the start in progress."""
        with connect(self.database) as connection:
            receipt = requests.receipt(connection, slug, request_id)
        assert receipt is not None
        if receipt["status"] == "rejected":
            return 409, {
                "reason": receipt["reason"],
                "detail": "start refused",
                "request_id": request_id,
            }
        with self._guards_lock:
            guard = self._guards.setdefault(request_id, Lock())
        if self.pause_before_guard_wait is not None:
            self.pause_before_guard_wait(request_id)
        if not guard.acquire(timeout=GUARD_WAIT_SECONDS):
            return 409, {"reason": "in_progress", "detail": "start in progress"}
        try:
            with connect(self.database) as connection:
                row = self._attempt_row(connection, slug, request_id)
            if row["task_id"] is not None or row["closed_at"] is not None:
                return self._start_result(row, 200)
            # Reserved with no task: only after a restart between steps 3 and 6.
            return self._create_and_link(slug, request_id, expected_output, caller_id, 200)
        finally:
            self._drop_guard(request_id, guard)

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
            workplaces = self._slugs()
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
        self._due_all: float | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopped = False

    def request(self, slug: str) -> None:
        self._due.setdefault(slug, time.monotonic() + DEBOUNCE_SECONDS)
        self._wake.set()

    def request_all(self) -> None:
        """Debounced refresh of every workplace; safe to call from any thread."""
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(self._request_all)

    def _request_all(self) -> None:
        if self._due_all is None:
            self._due_all = time.monotonic() + DEBOUNCE_SECONDS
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
        self._loop = asyncio.get_running_loop()
        _ACTIVE_LOOPS.append(self)
        try:
            await self._run()
        finally:
            _ACTIVE_LOOPS.remove(self)
            self._loop = None

    async def _run(self) -> None:
        next_timer = time.monotonic()
        while not self._stopped:
            now = time.monotonic()
            due = [slug for slug, deadline in self._due.items() if deadline <= now]
            if now >= next_timer or (self._due_all is not None and self._due_all <= now):
                self._due.clear()
                self._due_all = None
                await self._refresh_due()
                if now >= next_timer:
                    next_timer = now + REFRESH_SECONDS
                continue
            if due:
                for slug in due:
                    self._due.pop(slug)
                await self._refresh_due(due)
                continue
            next_due = min(
                [*self._due.values(), *([self._due_all] if self._due_all is not None else [])],
                default=next_timer,
            )
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=min(next_timer, next_due) - now)
            except TimeoutError:
                pass
