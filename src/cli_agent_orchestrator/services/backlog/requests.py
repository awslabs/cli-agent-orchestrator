"""Immutable request receipts and deterministic application to a refresh snapshot."""

import hashlib
import json
import sqlite3
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from . import facts, history
from .models import (
    DAY_MS,
    ITEM_FINAL,
    LOCAL_OPERATOR,
    Accept,
    Add,
    Approve,
    Cancel,
    ChangeCheck,
    ChangeWeight,
    Dependency,
    Hold,
    HoldIntent,
    Intent,
    Item,
    ObserveSource,
    Park,
    Pending,
    Principal,
    Priority,
    Reason,
    Release,
    Snapshot,
    Source,
    Unpark,
    parse_intent,
)


class RequestConflict(Exception):
    """The key is already bound to a different intent or principal."""


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def receipt(connection: sqlite3.Connection, workplace: str, request_id: str) -> dict | None:
    row = connection.execute(
        """SELECT r.request_id, r.received_at, COALESCE(o.status, 'pending') AS status,
                  o.reason, o.item_id, o.applied_at
           FROM backlog_requests r LEFT JOIN backlog_request_outcomes o
             ON o.workplace=r.workplace AND o.request_id=r.request_id
           WHERE r.workplace=? AND r.request_id=?""",
        (workplace, request_id),
    ).fetchone()
    return dict(row) if row is not None else None


def enqueue(
    connection: sqlite3.Connection,
    workplace: str,
    key: str,
    intent: Intent,
    actor: Principal,
    now: int,
    *,
    mirror: bool,
) -> dict:
    request_id = _digest(canonical(["backlog-request-v1", workplace, key]))
    payload = canonical(intent.model_dump(exclude_none=True))
    fingerprint = _digest(payload)
    original = connection.execute(
        """SELECT fingerprint,actor,trust,channel FROM backlog_requests
           WHERE workplace=? AND request_id=?""",
        (workplace, request_id),
    ).fetchone()
    if original is not None:
        if tuple(original) != (fingerprint, actor.identity, actor.trust, actor.channel):
            raise RequestConflict
    else:
        connection.execute(
            """INSERT INTO backlog_requests
               (workplace,request_id,fingerprint,actor,trust,channel,intent,received_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                workplace,
                request_id,
                fingerprint,
                actor.identity,
                actor.trust,
                actor.channel,
                payload,
                now,
            ),
        )
        connection.execute(
            "UPDATE backlog_workplaces SET input_revision=input_revision+1 WHERE slug=?",
            (workplace,),
        )
        history.record(
            connection,
            workplace,
            now,
            "request_recorded",
            actor=actor,
            mirror=mirror,
            request_id=request_id,
            request_kind=intent.kind,
            outcome="pending",
        )
    result = receipt(connection, workplace, request_id)
    assert result is not None
    return result


def pending(connection: sqlite3.Connection, workplace: str) -> list[Pending]:
    result = []
    for row in connection.execute(
        """SELECT r.* FROM backlog_requests r WHERE r.workplace=? AND NOT EXISTS (
               SELECT 1 FROM backlog_request_outcomes o
               WHERE o.workplace=r.workplace AND o.request_id=r.request_id
           ) ORDER BY r.sequence""",
        (workplace,),
    ):
        intent: Intent | None
        try:
            data = json.loads(row["intent"])
            if isinstance(data, dict) and data.get("kind") == "accept":
                intent = Accept.model_validate(data)
            else:
                intent = parse_intent(data)
        except (ValueError, TypeError, RecursionError):
            intent = None
        result.append(
            Pending(
                row["request_id"],
                intent,
                Principal(row["actor"], row["trust"], row["channel"]),
                row["received_at"],
            )
        )
    return result


@dataclass(frozen=True)
class Applied:
    request: Pending
    item_id: str | None = None
    reason: Reason | None = None
    approved: tuple[Item, ...] = ()


@dataclass
class Plan:
    snapshot: Snapshot
    outcomes: list[Applied]
    cancelled: set[str]


def _final(plan: Plan, item: Item) -> bool:
    projection = plan.snapshot.projections.get(item.item_id)
    return item.item_id in plan.cancelled or (
        projection is not None and projection.state in ITEM_FINAL
    )


def _replace(snapshot: Snapshot, item: Item, **changes: Any) -> Item:
    updated = replace(item, version=item.version + 1, **changes)
    snapshot.items[item.key] = updated
    return updated


def _approve(plan: Plan, request: Pending, intent: Approve, now: int) -> Applied:
    snapshot = plan.snapshot
    if intent.key is not None:
        item = snapshot.items.get(intent.key)
        if item is None:
            return Applied(request, reason="unknown_item")
        if _final(plan, item):
            return Applied(request, item.item_id, "item_final")
        if item.approved_at is not None:
            return Applied(request, item.item_id, "already_approved")
        targets = [item]
    else:
        targets = sorted(
            (
                entry
                for entry in snapshot.items.values()
                if entry.group == intent.group
                and entry.approved_at is None
                and not _final(plan, entry)
            ),
            key=lambda entry: entry.key,
        )
        if not targets:
            return Applied(request, reason="group_empty")
    item_id = targets[0].item_id if intent.key is not None else None
    hashes = [facts.validated_hash(item.check, snapshot.workplace.root) for item in targets]
    if any(check_hash is None for check_hash in hashes):
        return Applied(request, item_id, "invalid_check")
    approved = tuple(
        _replace(
            snapshot,
            item,
            approved_at=now,
            check_hash=check_hash,
            approved_by=request.principal.identity,
            approval_trust=request.principal.trust,
        )
        for item, check_hash in zip(targets, hashes)
    )
    return Applied(request, item_id, approved=approved)


def _creates_cycle(dependencies: dict[str, set[str]], item_id: str, target_id: str) -> bool:
    seen: set[str] = set()
    remaining = [target_id]
    while remaining:
        candidate = remaining.pop()
        if candidate == item_id:
            return True
        if candidate not in seen:
            seen.add(candidate)
            remaining.extend(dependencies.get(candidate, ()))
    return False


def _apply(plan: Plan, request: Pending, now: int) -> Applied:
    snapshot = plan.snapshot
    intent = request.intent
    if intent is None:
        return Applied(request, reason="invalid_intent")
    if isinstance(intent, Add):
        current = snapshot.items.get(intent.key)
        if current is not None:
            return Applied(request, current.item_id, "item_exists")
        payload = intent.model_dump(include={"check"}, exclude_none=True)
        check = payload.get("check")
        if check is not None and facts.validated_hash(check, snapshot.workplace.root) is None:
            return Applied(request, reason="invalid_check")
        item_id = str(uuid5(NAMESPACE_URL, "cao:backlog:item:" + request.request_id))
        snapshot.items[intent.key] = Item(
            item_id,
            intent.key,
            intent.title,
            intent.group,
            intent.priority,
            intent.weight,
            check,
            intent.source_key,
            request.principal.identity,
            now,
        )
        return Applied(request, item_id)
    if isinstance(intent, Approve):
        return _approve(plan, request, intent, now)
    if isinstance(intent, ObserveSource):
        old = snapshot.sources.get(intent.source_key)
        if old is not None and intent.source_generation <= old.generation:
            return Applied(request, reason="stale_generation")
        snapshot.sources[intent.source_key] = Source(
            intent.source_generation, intent.source_health, request.received_at
        )
        return Applied(request)
    if isinstance(intent, Accept):
        item = next(
            (item for item in snapshot.items.values() if item.item_id == intent.item_id), None
        )
    else:
        item = snapshot.items.get(intent.key)
    if item is None:
        return Applied(request, reason="unknown_item")
    item_id = item.item_id
    if _final(plan, item):
        return Applied(request, item_id, "item_final")

    if isinstance(intent, Cancel):
        plan.cancelled.add(item_id)
    elif isinstance(intent, Accept):
        if item.check_hash != intent.check_hash:
            return Applied(request, item_id, "check_changed")
        if request.principal != LOCAL_OPERATOR or not facts.addressed_to_local_operator(item.check):
            return Applied(request, item_id, "acceptance_unavailable")
    elif isinstance(intent, ChangeCheck):
        if item.approved_at is not None:
            return Applied(request, item_id, "check_frozen")
        check = intent.check.model_dump(exclude_none=True)
        if facts.validated_hash(check, snapshot.workplace.root) is None:
            return Applied(request, item_id, "invalid_check")
        _replace(snapshot, item, check=check)
    elif isinstance(intent, Priority):
        _replace(snapshot, item, priority=intent.priority)
    elif isinstance(intent, (Park, Unpark)):
        _replace(snapshot, item, park_reason=intent.reason if isinstance(intent, Park) else None)
    elif isinstance(intent, ChangeWeight):
        _replace(snapshot, item, weight=intent.weight)
    elif isinstance(intent, Dependency):
        other = snapshot.items.get(intent.dependency_key)
        if other is None:
            return Applied(request, item_id, "unknown_dependency")
        dependencies = snapshot.dependencies.setdefault(item_id, set())
        if intent.kind == "undepend":
            dependencies.discard(other.item_id)
        else:
            if _creates_cycle(snapshot.dependencies, item_id, other.item_id):
                return Applied(request, item_id, "dependency_cycle")
            dependencies.add(other.item_id)
    elif isinstance(intent, HoldIntent):
        target_id = None
        returns_at = None
        if intent.on == "none":
            returns_at = now + DAY_MS * (intent.return_days or 7)
        else:
            target = snapshot.items.get(intent.on.removeprefix("item:"))
            if target is None or target.item_id == item_id:
                return Applied(request, item_id, "invalid_hold_target")
            target_id = target.item_id
        snapshot.holds[request.request_id] = Hold(
            request.request_id,
            item_id,
            intent.who,
            intent.ask,
            target_id,
            request.principal.identity,
            now,
            returns_at,
        )
    elif isinstance(intent, Release):
        hold = snapshot.holds.get(intent.hold_id)
        if hold is None or hold.item_id != item_id or hold.closed_at is not None:
            return Applied(request, item_id, "unknown_hold")
        if request.principal.identity != hold.created_by and request.principal != LOCAL_OPERATOR:
            return Applied(request, item_id, "hold_refused")
        snapshot.holds[hold.hold_id] = replace(hold, closed_at=now)
    return Applied(request, item_id)


def plan_requests(snapshot: Snapshot, now: int) -> Plan:
    plan = Plan(deepcopy(snapshot), [], set())
    for request in snapshot.pending:
        plan.outcomes.append(_apply(plan, request, now))
    return plan
