"""Project committed CAO history into private OTLP logs without a receiver."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any

from cli_agent_orchestrator.clients.database import LAUNCH_END_REASONS
from cli_agent_orchestrator.constants import DATABASE_FILE
from cli_agent_orchestrator.models.delegation import EdgeSource, EdgeState
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.telemetry import intake
from cli_agent_orchestrator.telemetry.claude_filter import attribute
from cli_agent_orchestrator.telemetry.receiver import Output

logger = logging.getLogger(__name__)
PAGE = 100
CATCH_UP_PAGES = 10
POLL_S = 5
WARN_S = 60
# Spend at most 5% of the poll interval waiting for a busy database.
READ_TIMEOUT_S = POLL_S / 20
OUTPUT = "history.jsonl"
TERMINAL_ID = re.compile(r"[0-9a-f]{8}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
PROVIDERS = {item.value for item in ProviderType}
STATUSES = {item.value for item in TerminalStatus}
EDGE_SOURCES = {item.value for item in EdgeSource}
EDGE_STATES = {item.value for item in EdgeState}
JOURNAL = {
    "terminal.created",
    "terminal.ended",
    "message.queued",
    "message.delivered",
    "message.failed",
    "message.read",
    "assignment.opened",
    "assignment.closed",
    "needs_you.opened",
    "needs_you.closed",
    "store.gap",
    "store.pruned",
}
SOURCES = {
    "launch": ("launch_records", "id"),
    "status": ("launch_status_events", "id"),
    "journal": ("cao_events", "seq"),
}
LAUNCH_COLUMNS = (
    "id, terminal_id, provider, caller_id, created_at, ended_at, end_reason, "
    "outcome, outcome_recorded_at, outcome_reporter_id"
)
STATUS_COLUMNS = "id, terminal_id, status, created_at"
JOURNAL_COLUMNS = "seq, id, ts, kind, kind_version, subject_type, subject_id, payload"


def _checked(value: Any, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _enum(value: Any, choices: Any) -> str:
    return value if isinstance(value, str) and value in choices else "unknown"


def _positive(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def _timestamp(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        parsed = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
        age = parsed - EPOCH
        return _positive((age.days * 86400 + age.seconds) * 10**9 + age.microseconds * 1000)
    except (ValueError, OverflowError):
        return None


def _payload(raw: Any) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


@dataclass
class PhaseSweep:
    """Reader-local position for revisiting mutable launch rows."""

    store: str | None = None
    position: int = 0


def _page_limit(position: int, high: int) -> int:
    return PAGE * CATCH_UP_PAGES if high - position > PAGE else PAGE


class Projection:
    """One bounded pass over a read snapshot, with output positions kept by the caller."""

    def __init__(self, conn: sqlite3.Connection, state: dict[str, Any], now: datetime) -> None:
        self.conn, self.state, self.now = conn, state, now
        settings = settings_service.get_event_settings()
        self.enabled = settings["enabled"]
        self.cutoff = (now - timedelta(days=min(settings["retention_days"], 365000))).isoformat()
        columns = _columns(conn, "launch_records")
        uid = "launch_uid" if "launch_uid" in columns else "NULL AS launch_uid"
        confirmed = (
            "start_confirmed_at"
            if "start_confirmed_at" in columns
            else "NULL AS start_confirmed_at"
        )
        self.launch_columns = f"{LAUNCH_COLUMNS}, {uid}, {confirmed}"
        # The fields that build launch identity are fixed when the row is allocated.
        # Starts, ends and outcomes can arrive or change after it was exported.
        self.anchor_columns = {
            "launch": f"id, terminal_id, provider, caller_id, created_at, {uid}",
            "status": STATUS_COLUMNS,
            "journal": JOURNAL_COLUMNS,
        }
        self.cutoff_ns = _timestamp(self.cutoff) or 0
        self.lines: list[dict[str, Any]] = []
        self.tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

    def record(
        self,
        name: str,
        stamp: int | None,
        key: str,
        *,
        backfill: bool = False,
        **values: Any,
    ) -> None:
        if stamp is None:
            return
        facts = {
            "event.name": name,
            "cao.record.id": key,
            "cao.history": True,
            "cao.history.backfill": backfill,
            "cao.source": "cao",
            **values,
        }
        resource = {k: facts.pop(k) for k in ("cao.terminal.id", "cao.provider") if k in facts}
        record = {
            "timeUnixNano": str(stamp),
            "body": {"stringValue": name},
            "attributes": [attribute(k, v) for k, v in facts.items() if v is not None],
        }
        self.lines.append(
            {
                "resource": {
                    "attributes": [attribute(k, v) for k, v in resource.items() if v is not None]
                },
                "scopeLogs": [{"scope": {"name": "cao.history"}, "logRecords": [record]}],
            }
        )

    def key(self, source: str, row_id: int, phase: str = "") -> str:
        return f"{self.state['store']}:{source}:{row_id}{phase}"

    def launch_fields(self, launch: sqlite3.Row) -> dict[str, Any]:
        uid = _checked(launch["launch_uid"], UUID)
        key = (
            {"cao.launch.id": uid}
            if uid
            else {"cao.launch.legacy_id": self.key("launch", launch["id"])}
        )
        return {
            **key,
            "cao.terminal.id": _checked(launch["terminal_id"], TERMINAL_ID),
            "cao.provider": _enum(launch["provider"], PROVIDERS),
        }

    def launch(self, row: sqlite3.Row, backfill: bool) -> None:
        facts = self.launch_fields(row)
        facts["cao.caller.id"] = _checked(row["caller_id"], TERMINAL_ID)
        facts["cao.history.sequence"] = row["id"]
        self.record(
            "cao.launch.recorded",
            _timestamp(row["created_at"]),
            self.key("launch", row["id"]),
            backfill=backfill,
            **facts,
        )

    def phases(self, row: sqlite3.Row) -> None:
        seen = self.state["phases"]
        index = str(row["id"])
        previous = seen.get(index, {})
        facts = self.launch_fields(row)
        for name, column, extra in (
            ("started", "start_confirmed_at", {}),
            (
                "ended",
                "ended_at",
                {"cao.launch.end_reason": _enum(row["end_reason"], LAUNCH_END_REASONS)},
            ),
            (
                "reported",
                "outcome_recorded_at",
                {
                    "cao.launch.outcome": _enum(row["outcome"], ("success", "failure")),
                    "cao.reporter.id": _checked(row["outcome_reporter_id"], TERMINAL_ID),
                },
            ),
        ):
            ns = _timestamp(row[column])
            if ns is None or ns < self.cutoff_ns:
                continue
            version = [ns, *extra.values()]
            if previous.get(name) == version:
                continue
            revision = ":".join(str(part) for part in version)
            self.record(
                f"cao.launch.{name}",
                ns,
                self.key("launch", row["id"], f":{name}:{revision}"),
                backfill=ns <= self.state["backfill_ns"],
                **facts,
                **extra,
            )
            previous[name] = version
            seen[index] = previous

    def status(self, row: sqlite3.Row, backfill: bool) -> None:
        terminal = _checked(row["terminal_id"], TERMINAL_ID)
        if terminal:
            self.record(
                "cao.status.observed",
                _timestamp(row["created_at"]),
                self.key("status", row["id"]),
                backfill=backfill,
                **{
                    "cao.terminal.id": terminal,
                    "cao.status": _enum(row["status"], STATUSES),
                    "cao.history.sequence": row["id"],
                    "cao.match": "unknown",
                },
            )

    def journal(self, row: sqlite3.Row, backfill: bool) -> None:
        kind = row["kind"]
        key = _checked(row["id"], UUID)
        if kind not in JOURNAL or key is None or row["kind_version"] != 1:
            return
        data = _payload(row["payload"])
        if data is None:
            self.gap("invalid_journal_record", key)
            return
        facts: dict[str, Any] = {}
        stamp = _timestamp(row["ts"])
        subject = row["subject_id"]
        numeric_subject = (
            int(subject)
            if isinstance(subject, str) and re.fullmatch(r"[0-9]{1,18}", subject)
            else None
        )
        if kind.startswith("terminal."):
            facts["cao.terminal.id"] = _checked(subject, TERMINAL_ID)
            if kind == "terminal.created":
                facts["cao.caller.id"] = _checked(data.get("caller_id"), TERMINAL_ID)
                facts["cao.provider"] = _enum(data.get("provider"), PROVIDERS)
            if kind == "terminal.ended":
                facts["cao.launch.end_reason"] = _enum(data.get("reason"), LAUNCH_END_REASONS)
        elif kind.startswith("message."):
            facts["cao.message.id"] = _positive(data.get("inbox_id"))
            facts["cao.message.attempts"] = _positive(data.get("attempts"))
            facts["cao.terminal.id"] = _checked(data.get("receiver_id"), TERMINAL_ID)
            facts["cao.sender.id"] = _checked(data.get("sender_id"), TERMINAL_ID)
            if type(data.get("final")) is bool:
                facts["cao.message.final"] = data["final"]
            if kind == "message.failed":
                facts["cao.message.error_kind"] = _enum(
                    data.get("error_kind"), ("delivery_failure", "orphaned_receiver")
                )
        elif kind.startswith("assignment."):
            facts["cao.terminal.id"] = _checked(data.get("worker_id"), TERMINAL_ID)
            facts["cao.caller.id"] = _checked(data.get("caller_id"), TERMINAL_ID)
            facts["cao.assignment.source"] = _enum(data.get("source"), EDGE_SOURCES)
            facts["cao.assignment.id"] = numeric_subject
            if kind == "assignment.closed":
                facts["cao.assignment.state"] = _enum(data.get("state"), EDGE_STATES)
        elif kind.startswith("needs_you."):
            facts["cao.wait.id"] = numeric_subject
            facts["cao.wait.kind"] = _enum(data.get("kind"), ("plan_approval",))
            stamp = _timestamp(
                data.get("raised_at") if kind.endswith(".opened") else data.get("closed_at")
            )
        else:
            for field in ("dropped", "deleted", "first_seq", "last_seq"):
                facts[f"cao.history.{field}"] = _positive(data.get(field))
        facts["cao.history.sequence"] = row["seq"]
        self.record(f"cao.{kind}", stamp, key, backfill=backfill, **facts)

    def gap(self, reason: str, key: str | None = None) -> None:
        ns = _timestamp(self.now.isoformat())
        facts: dict[str, Any] = {"cao.history.reason": reason}
        self.record(
            "cao.history.gap",
            ns,
            key or f"{self.state['store']}:gap:{reason}:{ns}",
            **facts,
        )

    def high_water(self, source: str) -> int:
        table, key = SOURCES[source]
        return self.conn.execute(f"SELECT max({key}) FROM {table}").fetchone()[0] or 0

    def backfill_boundary(self) -> None:
        self.state["backfill_ns"] = _timestamp(self.now.isoformat())
        self.state["initial"] = {
            source: self.high_water(source)
            for source, (table, _) in SOURCES.items()
            if table in self.tables
        }

    def anchor_digest(self, source: str, position: int) -> str | None:
        table, key = SOURCES[source]
        if table not in self.tables:
            return None
        row = self.conn.execute(
            f"SELECT {self.anchor_columns[source]} FROM {table} WHERE {key}=?", (position,)
        ).fetchone()
        # Persist the digest only. The raw journal payload can contain unexported fields.
        return sha256(repr(tuple(row)).encode()).hexdigest() if row is not None else None

    def anchors_match(self, anchors: dict[str, list[Any]]) -> bool:
        for source, (position, expected) in anchors.items():
            actual = self.anchor_digest(source, position)
            if actual == expected:
                continue
            if actual is None and source == "journal" and self.journal_pruned(position):
                continue
            return False
        return True

    def journal_pruned(self, position: int) -> bool:
        if "cao_events" not in self.tables:
            return False
        floor = self.conn.execute("SELECT min(seq) FROM cao_events").fetchone()[0]
        if floor is not None and floor > position:
            return True  # The retention marker for this row may also have aged out.
        for (raw,) in self.conn.execute(
            "SELECT payload FROM cao_events WHERE kind='store.pruned' AND seq>?", (position,)
        ):
            data = _payload(raw)
            if data:
                first = _positive(data.get("first_seq"))
                last = _positive(data.get("last_seq"))
                if first is not None and last is not None and first <= position <= last:
                    return True
        return False

    def remember_anchors(self) -> None:
        for source, position in self.state["positions"].items():
            digest = self.anchor_digest(source, position)
            if digest is not None:
                self.state["anchors"][source] = [position, digest]

    def read_status(self, position: int, initial: int) -> int:
        high = self.high_water("status")
        if high <= position:
            return position
        limit = _page_limit(position, high)
        # Skip the old rows in SQLite while retaining ID order. The timestamp
        # check is exact in Python because SQLite rounds julianday to milliseconds.
        rows = self.conn.execute(
            f"SELECT {STATUS_COLUMNS} FROM launch_status_events WHERE id>? "
            "AND julianday(created_at) >= julianday(?) ORDER BY id LIMIT ?",
            (position, self.cutoff, limit),
        ).fetchall()
        for row in rows:
            if (_timestamp(row["created_at"]) or 0) >= self.cutoff_ns:
                self.status(row, row["id"] <= initial)
        return rows[-1]["id"] if len(rows) == limit else high

    def run(self, sweep: int) -> int:
        positions, initial = self.state["positions"], self.state["initial"]
        reset_reason = self.state.pop("reset_reason", None)
        if reset_reason:
            self.gap(reset_reason, f"{self.state['store']}:gap:{reset_reason}")
        if not self.state.get("coverage_sent"):
            self.record(
                "cao.history.coverage",
                self.state["first_ns"],
                f"{self.state['store']}:coverage",
                **{
                    "cao.history.window": "retained",
                    "cao.history.tail": "unknown",
                    "cao.history.journal_enabled": self.enabled,
                },
            )
            self.state["coverage_sent"] = True
        if self.state.get("journal_enabled", True) and not self.enabled:
            self.gap("journal_disabled")
        self.state["journal_enabled"] = self.enabled
        if "cao_events" in self.tables:
            floor = self.conn.execute("SELECT min(seq) FROM cao_events").fetchone()[0]
            if floor is not None and floor > positions.get("journal", 0) + 1:
                self.gap("journal_before_retained_window", self.key("journal", floor, ":floor"))
                positions["journal"] = floor - 1
        if "cao_events" not in self.tables and not self.state.get("journal_missing"):
            self.gap("journal_unavailable")
            self.state["journal_missing"] = True
        for source, fields, visit in (
            ("launch", self.launch_columns, self.launch),
            ("journal", JOURNAL_COLUMNS, self.journal),
        ):
            table, key = SOURCES[source]
            if table not in self.tables:
                continue
            position = positions.get(source, 0)
            limit = _page_limit(position, self.high_water(source))
            for row in self.conn.execute(
                f"SELECT {fields} FROM {table} WHERE {key}>? ORDER BY {key} LIMIT ?",
                (position, limit),
            ):
                if (
                    source == "journal"
                    or (_timestamp(row["created_at"]) or 0) >= self.cutoff_ns
                    or (source == "launch" and row["ended_at"] is None)
                ):
                    visit(row, row[key] <= initial.get(source, 0))
                if source == "launch":
                    self.phases(row)
                positions[source] = row[key]
        if "launch_status_events" in self.tables:
            position = self.read_status(positions.get("status", 0), initial.get("status", 0))
            if position:
                positions["status"] = position
        return self.sweep_phases(sweep) if "launch_records" in self.tables else 0

    def sweep_phases(self, position: int) -> int:
        seen = self.state["phases"]
        for index, phases in list(seen.items()):
            current = {name: value for name, value in phases.items() if value[0] >= self.cutoff_ns}
            if current:
                seen[index] = current
            else:
                del seen[index]
        # Bound rows examined, including old launches with no current phases.
        rows = self.conn.execute(
            f"SELECT {self.launch_columns} FROM launch_records WHERE id>? AND id<=? ORDER BY id LIMIT ?",
            (position, self.state["positions"].get("launch", 0), PAGE),
        ).fetchall()
        for row in rows:
            self.phases(row)
        return rows[-1]["id"] if len(rows) == PAGE else 0


def _new_state(reset_reason: str | None = None) -> dict[str, Any]:
    return {
        "version": 2,
        "store": str(uuid.uuid4()),
        "first_ns": None,
        "positions": {},
        "anchors": {},
        "phases": {},
        "reset_reason": reset_reason,
    }


def _checkpoint(path: Path) -> dict[str, Any]:
    try:
        with os.fdopen(intake.open_private(path, os.O_RDONLY), "rb") as file:
            state: dict[str, Any] = json.load(file)
    except FileNotFoundError:
        return _new_state()
    if state["version"] != 2:
        raise ValueError("unsupported history checkpoint version")
    return state


def project(
    database: Path, folder: Path, *, resume: bool = False, sweep: PhaseSweep | None = None
) -> None:
    """Project one batch. The lock spans the snapshot, append and checkpoint."""
    sweep = sweep if sweep is not None else PhaseSweep()
    folder.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise OSError("history directory must be private")
        with os.fdopen(
            intake.open_private(folder / "history.lock", os.O_CREAT | os.O_RDWR), "wb"
        ) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stat = database.stat()
            path = folder / "history-state.json"
            state = _checkpoint(path)
            with closing(
                sqlite3.connect(
                    database.resolve().as_uri() + "?mode=ro", uri=True, timeout=READ_TIMEOUT_S
                )
            ) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                projection = Projection(conn, state, datetime.now(timezone.utc))
                pending = state.get("pending_anchors", {})
                if not projection.anchors_match(state["anchors"]) or not projection.anchors_match(
                    pending
                ):
                    projection.state = state = _new_state("database_replaced")
                    pending = {}
                first = state["first_ns"] is None
                if first or resume:
                    projection.backfill_boundary()
                if first:
                    state["first_ns"] = state["backfill_ns"]
                before = json.dumps(state, sort_keys=True)
                previous_anchors = pending or state["anchors"].copy()
                sweep_position = sweep.position if sweep.store == state["store"] else 0
                next_sweep = projection.run(sweep_position)
                projection.remember_anchors()
                state.pop("pending_anchors", None)
            if not os.path.samestat(database.stat(), stat):
                raise OSError("database replaced during history read")
            if first or (projection.lines and state["anchors"] != previous_anchors):
                # Persist IDs and the rows they refer to before appending, without
                # advancing the cursors. A replaced DB cannot reuse IDs after a
                # crash between the append and the final checkpoint.
                prepared = json.loads(before)
                prepared["pending_anchors"] = state["anchors"]
                intake.write_json(path, prepared)
                os.fsync(fd)
            if projection.lines:
                output = Output(folder, OUTPUT, sync_each=False)
                try:
                    for resource in projection.lines:
                        line = (
                            json.dumps({"resourceLogs": [resource]}, separators=(",", ":")) + "\n"
                        )
                        output.append(line.encode())
                    output.sync()
                finally:
                    os.close(output.fd)
                os.fsync(fd)
            if before != json.dumps(state, sort_keys=True):
                intake.write_json(path, state)
                os.fsync(fd)
            sweep.store, sweep.position = state["store"], next_sweep
    finally:
        os.close(fd)


async def daemon() -> None:
    """A server-owned background reader, independent of the native receiver."""
    failed = False
    resume = True
    sweep = PhaseSweep()
    last_warning = float("-inf")
    while True:
        try:
            if await asyncio.to_thread(intake.enabled, strict=True):
                await asyncio.to_thread(
                    project, DATABASE_FILE, intake.TELEMETRY_DIR, resume=resume, sweep=sweep
                )
                if failed:
                    logger.info("Telemetry history is being stored again")
                failed = resume = False
            else:
                resume = True
        except Exception as exc:
            if isinstance(exc, settings_service.SettingsUnreadableError):
                resume = True
            now = time.monotonic()
            if now - last_warning >= WARN_S:
                logger.warning("Telemetry history unavailable (%s)", type(exc).__name__)
                last_warning = now
            failed = True
        await asyncio.sleep(POLL_S)
