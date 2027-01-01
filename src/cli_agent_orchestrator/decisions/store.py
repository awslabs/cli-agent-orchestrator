"""Failure-isolated record storage with independent decision and launch updates."""

import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import or_
from sqlalchemy.orm import Session, sessionmaker

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.constants import DB_DIR
from cli_agent_orchestrator.decisions.hashing import (
    InsecureKeyError,
    InvalidKeyError,
    KeyCache,
    cleanup_temps,
    rotate_key,
)

logger = logging.getLogger(__name__)
STATUS_WINDOW_HOURS = 24
# #1199: JSON-list columns, and the columns update_match may write.
_LIST_COLUMNS = ("options", "match_needs", "match_covered")
MATCH_COLUMNS = (
    "match_rule",
    "match_needs",
    "match_covered",
    "match_tiebreak",
    "match_from",
    "match_pick",
    "catalog_version",
    "catalog_hash",
)
# A transient value: the canonical catalog text, hashed here and never stored.
CATALOG_TEXT = "catalog_canonical"


def _count_label(reason: str | None, decision_status: str | None) -> str:
    if reason is not None:
        return reason
    if decision_status in ("pending", "interrupted"):
        return decision_status
    return "answer"


def read_decider_status(
    database_file: Path | None = None, *, now: datetime | None = None
) -> dict[str, Any]:
    """Each decider's last outcome and its counts by reason over the last 24 hours.

    The database is opened read-only, so a missing one is reported, never created, and an
    old one is never migrated. Only labels are selected: no hash, message size or profile.
    """
    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.clients.schema_migrations import connect_checked

    current = database.as_utc(now) or datetime.now(timezone.utc)
    since = current - timedelta(hours=STATUS_WINDOW_HOURS)
    result: dict[str, Any] = {
        "window_hours": STATUS_WINDOW_HOURS,
        "since": since.isoformat(),
        "available": False,
        "deciders": {},
    }
    path = database_file if database_file is not None else constants.DATABASE_FILE
    deciders: dict[str, dict[str, Any]] = {}
    try:
        # isolation_level=None: autocommit, so the explicit BEGIN below starts the only
        # transaction on this connection; nothing it does is a write.
        with closing(connect_checked(path, mode="ro", isolation_level=None)) as db:
            # One read transaction, so `last` and `counts` come from the same snapshot.
            db.execute("BEGIN")
            for name, point, outcome, reason, decision_status, created_at in db.execute(
                "SELECT decider, point, outcome, reason, decision_status, created_at "
                "FROM decision_records WHERE id IN (SELECT MAX(id) FROM decision_records "
                "WHERE decider IS NOT NULL GROUP BY decider)"
            ):
                try:
                    created_at = datetime.fromisoformat(created_at).isoformat()
                except (TypeError, ValueError):
                    pass
                last = {
                    "point": point,
                    "outcome": outcome,
                    "reason": reason,
                    "decision_status": decision_status,
                }
                deciders[name] = {"last": {**last, "created_at": created_at}, "counts": {}}
            # Compare in the stored format, as the ORM does for `cao decisions list --since`.
            for name, reason, decision_status, count in db.execute(
                "SELECT decider, reason, decision_status, COUNT(*) FROM decision_records "
                "WHERE decider IS NOT NULL AND created_at >= ? "
                "GROUP BY decider, reason, decision_status",
                (since.strftime("%Y-%m-%d %H:%M:%S.%f"),),
            ):
                counts = deciders.setdefault(name, {"last": None, "counts": {}})["counts"]
                label = _count_label(reason, decision_status)
                counts[label] = counts.get(label, 0) + count
    except (sqlite3.Error, OSError, RuntimeError):
        # Missing, locked, foreign or pre-decision databases report as unavailable.
        return result
    result.update(available=True, deciders=deciders)
    return result


class DecisionStore:
    def __init__(
        self,
        sessions: sessionmaker[Session] | None = None,
        key_path: Path | None = None,
        *,
        emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.sessions = sessions if sessions is not None else database.SessionLocal
        self.key_path = key_path if key_path is not None else DB_DIR / "decision-hash.key"
        self._shadow_rows: set[int] = set()
        self._key = KeyCache(self.key_path)
        if emit is None:
            from cli_agent_orchestrator.decisions.telemetry import emit_record

            emit = emit_record
        self.emit = emit

    def insert(self, values: dict[str, Any], message: str | None = None) -> int | None:
        try:
            data: dict[Any, Any] = dict(values)
            if data.get("outcome") == "rejected":
                data.update(launch_status="not_launched", decision_status="done", terminal_id=None)
            if message is not None:
                data["message_hash"], data["hash_key_id"] = self._key.digest(message)
                data["message_bytes"] = len(message.encode("utf-8"))
            if isinstance(data.get("probabilities"), dict):
                data["probabilities"] = json.dumps(data["probabilities"])
            # #1099: provider.route's per-launch options, as a JSON list; #1199: the match's
            # needs and covered needs, the same way.
            self._lists(data)
            self._catalog_hash(data)
            with self.sessions() as db:
                row = database.DecisionRecordModel(**data)
                db.add(row)
                db.commit()
                record_id = int(row.id)
                if row.outcome == "rejected":
                    self._emit(self._dict(row))
                return record_id
        except InvalidKeyError:
            logger.warning(
                "Decision hash key file %s is invalid; records are not written", self.key_path.name
            )
            return None
        except InsecureKeyError:
            logger.warning(
                "Decision hash key file %s cannot be restricted to 0600; records are not written",
                self.key_path.name,
            )
            return None
        except Exception:
            logger.warning("Decision record insert failed")
            return None

    @staticmethod
    def _lists(data: dict[Any, Any]) -> None:
        for key in _LIST_COLUMNS:
            if isinstance(data.get(key), (list, tuple)):
                data[key] = json.dumps(list(data[key]))

    def _catalog_hash(self, data: dict[Any, Any]) -> None:
        """#1199: replace the transient catalog text with its keyed hash, never storing it."""
        text = data.pop(CATALOG_TEXT, None)
        if isinstance(text, str):
            data["catalog_hash"], key_id = self._key.digest(text)
            data.setdefault("hash_key_id", key_id)

    @staticmethod
    def _dict(row: Any) -> dict[str, Any]:
        data = {
            column.name: getattr(row, column.name)
            for column in database.DecisionRecordModel.__table__.columns
        }
        if data["probabilities"] is not None:
            data["probabilities"] = json.loads(data["probabilities"])
        for key in _LIST_COLUMNS:
            if data[key] is not None:
                data[key] = json.loads(data[key])
        for key in ("created_at", "updated_at"):
            if isinstance(data[key], datetime):
                data[key] = data[key].isoformat()
        return data

    def _emit(self, row: dict[str, Any]) -> None:
        try:
            self.emit(row)
        except Exception:
            logger.warning("Decision telemetry export failed")

    def shadow_started(self, record_id: int) -> None:
        self._shadow_rows.add(record_id)

    def update_decision(self, record_id: int, values: dict[str, Any], *, emit: bool = True) -> None:
        try:
            data: dict[Any, Any] = dict(values)
            if isinstance(data.get("probabilities"), dict):
                data["probabilities"] = json.dumps(data["probabilities"])
            data["updated_at"] = datetime.now(timezone.utc)
            with self.sessions() as db:
                changed = (
                    db.query(database.DecisionRecordModel)
                    .filter_by(id=record_id, decision_status="pending")
                    .update(data)
                )
                db.commit()
                row = db.get(database.DecisionRecordModel, record_id)
                if changed and emit and row is not None:
                    self._emit(self._dict(row))
                    if row.launch_status != "pending":
                        self._shadow_rows.discard(record_id)
        except Exception:
            logger.warning("Decision record update failed")

    def update_match(self, record_ids: tuple[int, ...], values: dict[str, Any]) -> None:
        """#1199: write a match's columns onto rows no match has written yet.

        Only the match columns are written, and only where match_rule is still NULL, so a
        shadow feature job can add its would-be match to rows already finished at launch,
        and nothing ever overwrites one. Records only; nothing is emitted.

        A row's one hash_key_id names the key of its message hash and its catalog hash. The
        catalog hash is computed here under the current key, so it is written only onto a row
        whose hash_key_id names that key, or that has none yet and gets it. A row hashed under
        a key rotated since (``cao decisions purge --rotate-key``) is left without a match.
        """
        try:
            data: dict[Any, Any] = dict(values)
            self._catalog_hash(data)
            self._lists(data)
            if set(data) - set(MATCH_COLUMNS) - {"hash_key_id"}:
                raise ValueError("update_match writes the match columns only")
            key_id = data.pop("hash_key_id", None)
            data["updated_at"] = datetime.now(timezone.utc)
            model = database.DecisionRecordModel
            with self.sessions() as db:
                for record_id in record_ids:
                    query = db.query(model).filter(
                        model.id == record_id, model.match_rule.is_(None)
                    )
                    if key_id is None:
                        query.update(data)
                    else:
                        query.filter(
                            or_(model.hash_key_id == key_id, model.hash_key_id.is_(None))
                        ).update({**data, "hash_key_id": key_id})
                db.commit()
        except Exception:
            logger.warning("Decision match update failed")

    def bind(
        self,
        record_ids: tuple[int, ...],
        *,
        launch_status: str,
        terminal_id: str | None = None,
        launched_model: str | None = None,
        model_honored: bool | None = None,
        not_honored: bool = False,
    ) -> None:
        for record_id in record_ids:
            try:
                with self.sessions() as db:
                    query = db.query(database.DecisionRecordModel).filter_by(
                        id=record_id, launch_status="pending"
                    )
                    values: dict[Any, Any] = dict(
                        launch_status=launch_status,
                        terminal_id=terminal_id,
                        launched_model=launched_model,
                        model_honored=model_honored,
                        updated_at=datetime.now(timezone.utc),
                    )
                    current = (
                        db.get(database.DecisionRecordModel, record_id) if not_honored else None
                    )
                    # Only an on-mode model decision changed the launch, so only it was not honored.
                    if (
                        current is not None
                        and current.point == "model.route"
                        and current.state == "on"
                    ):
                        values.update(outcome="fallback", reason="not_honored", applied_value=None)
                    changed = query.update(values)
                    if not changed and launch_status == "launch_failed":
                        db.query(database.DecisionRecordModel).filter_by(
                            id=record_id, launch_status="launched"
                        ).update(
                            {
                                "launch_status": "launch_failed",
                                "updated_at": datetime.now(timezone.utc),
                            }
                        )
                    db.commit()
                    row = db.get(database.DecisionRecordModel, record_id)
                    if changed and row is not None:
                        if record_id not in self._shadow_rows:
                            self._emit(self._dict(row))
                        elif row.decision_status != "pending":
                            self._shadow_rows.discard(record_id)
            except Exception:
                logger.warning("Decision launch bind failed")

    def get(self, record_id: int) -> dict[str, Any] | None:
        with self.sessions() as db:
            row = db.get(database.DecisionRecordModel, record_id)
            return self._dict(row) if row is not None else None

    def list(
        self, *, point: str | None = None, since: datetime | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self.sessions() as db:
            query = db.query(database.DecisionRecordModel)
            if point is not None:
                query = query.filter_by(point=point)
            if since is not None:
                query = query.filter(database.DecisionRecordModel.created_at >= since)
            return [
                self._dict(row)
                for row in query.order_by(database.DecisionRecordModel.id.desc())
                .limit(max(1, min(limit, 10000)))
                .all()
            ]

    def sweep(self) -> None:
        try:
            cleanup_temps(self.key_path)
            with self.sessions() as db:
                pending = or_(
                    database.DecisionRecordModel.decision_status == "pending",
                    database.DecisionRecordModel.launch_status == "pending",
                )
                ids = [
                    int(row.id)
                    for row in db.query(database.DecisionRecordModel.id)
                    .filter(pending, database.DecisionRecordModel.outcome != "rejected")
                    .all()
                ]
                for record_id in ids:
                    row = db.get(database.DecisionRecordModel, record_id)
                    if row is None:
                        continue
                    accepted_shadow = row.state == "shadow" and (
                        row.decision_status in ("pending", "interrupted")
                        or row.latency_ms is not None
                    )
                    decision_changed = (
                        db.query(database.DecisionRecordModel)
                        .filter_by(id=record_id, decision_status="pending")
                        .update({"decision_status": "interrupted"})
                    )
                    launch_changed = (
                        db.query(database.DecisionRecordModel)
                        .filter_by(id=record_id, launch_status="pending")
                        .update({"launch_status": "unknown"})
                    )
                    db.commit()
                    row = db.get(database.DecisionRecordModel, record_id)
                    emission_changed = decision_changed if accepted_shadow else launch_changed
                    if emission_changed and row is not None:
                        self._emit(self._dict(row))
                    self._shadow_rows.discard(record_id)
        except Exception:
            logger.warning("Decision startup sweep failed")

    @staticmethod
    def _purge(db: Session, before: datetime | None) -> int:
        query = db.query(database.DecisionRecordModel)
        if before is not None:
            query = query.filter(database.DecisionRecordModel.created_at < before)
        return int(query.delete())

    def purge(
        self,
        *,
        before: datetime | None = None,
        rotate: bool = False,
        session: Session | None = None,
        all_records: bool = False,
    ) -> int:
        if (before is None) == (not all_records):
            raise ValueError("provide exactly one of before or all_records")
        if session is not None:
            if rotate:
                raise ValueError("key rotation requires a store-owned transaction")
            return self._purge(session, before)
        with self.sessions() as db:
            count = self._purge(db, before)
            db.commit()
        if rotate:
            rotate_key(self.key_path)
        return count
