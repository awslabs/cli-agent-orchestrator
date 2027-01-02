"""Immutable request receipts and deterministic application to a refresh snapshot."""

import hashlib
import json
import sqlite3
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from . import facts, history
from .models import (
    APPLIED_SLICE2_KINDS,
    DAY_MS,
    GITHUB_CLOCK_SKEW_MS,
    GITHUB_SOURCE_PREFIX,
    ITEM_FINAL,
    LOCAL_OPERATOR,
    SLICE2_KINDS,
    Accept,
    Add,
    Approve,
    Attempt,
    BindConductor,
    Cancel,
    ChangeCheck,
    ChangeWeight,
    ClearConductor,
    CloseAttempt,
    Dependency,
    GitHubRecord,
    Hold,
    HoldIntent,
    Intent,
    Item,
    ObserveAttempt,
    ObserveSource,
    Park,
    Pending,
    Principal,
    Priority,
    Reason,
    Release,
    Snapshot,
    Source,
    Start,
    Unpark,
    agent_launch,
    parse_any_intent,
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


def request_id_for(workplace: str, key: str) -> str:
    return _digest(canonical(["backlog-request-v1", workplace, key]))


def identity(workplace: str, key: str, intent: Intent) -> tuple[str, str]:
    """The request ID and the body fingerprint, as every request derives them."""
    return request_id_for(workplace, key), _digest(canonical(intent.model_dump(exclude_none=True)))


def recorded(
    connection: sqlite3.Connection, workplace: str, request_id: str
) -> tuple[str, str, str, str] | None:
    row = connection.execute(
        """SELECT fingerprint,actor,trust,channel FROM backlog_requests
           WHERE workplace=? AND request_id=?""",
        (workplace, request_id),
    ).fetchone()
    return tuple(row) if row is not None else None


def record_request(
    connection: sqlite3.Connection,
    workplace: str,
    request_id: str,
    intent: Intent,
    actor: Principal,
    now: int,
) -> None:
    """Insert a request row that its caller gives an outcome in the same transaction."""
    payload = canonical(intent.model_dump(exclude_none=True))
    connection.execute(
        """INSERT INTO backlog_requests
           (workplace,request_id,fingerprint,actor,trust,channel,intent,received_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (
            workplace,
            request_id,
            _digest(payload),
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


def pending(
    connection: sqlite3.Connection, workplace: str, *, apply_attempts: bool = False
) -> list[Pending]:
    """Pending rows in sequence order. Slice 2 rows this binary doesn't apply stay pending."""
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
            kind = data.get("kind") if isinstance(data, dict) else None
            if kind in SLICE2_KINDS and not (apply_attempts and kind in APPLIED_SLICE2_KINDS):
                continue
            if kind == "accept":
                intent = Accept.model_validate(data)
            elif kind == "bind_conductor":
                intent = BindConductor.model_validate(data)
            elif kind == "clear_conductor":
                intent = ClearConductor.model_validate(data)
            elif apply_attempts:
                intent = parse_any_intent(data)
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
    # Bind and clear requests apply in the write transaction, from rows read after the fence.
    bindings: list[Pending] = field(default_factory=list)
    operator_user_holds: bool = False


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
    if intent.group is not None:
        # A later add in this pass inherits from the receipt this approval writes.
        snapshot.group_approvals[intent.group] = (
            request.principal.identity,
            request.principal.trust,
        )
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


def _bound_conductor(snapshot: Snapshot, request: Pending) -> bool:
    launch = agent_launch(request.principal)
    return launch is not None and launch == snapshot.conductor_launch


def _inherited(snapshot: Snapshot, request: Pending, item: Item) -> Item | None:
    """The bound conductor's own add into an approved group is approved in the same step.

    It takes the group receipt's actor and trust (the user's decision 2, 2026-12-18). A
    propose, a worker's add, or an add from a launch no longer bound stays a draft.
    """
    intent = request.intent
    if not isinstance(intent, Add) or intent.kind != "add" or item.group is None:
        return None
    receipt = snapshot.group_approvals.get(item.group)
    if receipt is None or not _bound_conductor(snapshot, request):
        return None
    check_hash = facts.validated_hash(item.check, snapshot.workplace.root)
    if check_hash is None:
        return None
    actor, trust = receipt
    return replace(
        item,
        approved_at=item.created_at,
        check_hash=check_hash,
        approved_by=actor,
        approval_trust=trust,
    )


def _not_own_item(snapshot: Snapshot, request: Pending, item: Item) -> bool:
    """2c's extra conditions for agent principals, checked at application (§2.6)."""
    launch = agent_launch(request.principal)
    if launch is None:
        return False
    intent = request.intent
    if isinstance(intent, (ChangeCheck, Priority, Unpark)) or (
        isinstance(intent, Dependency) and intent.kind == "undepend"
    ):
        # Only on items this launch created: after a relaunch, they belong to the operator.
        return item.created_by != request.principal.identity
    if isinstance(intent, HoldIntent) and not _bound_conductor(snapshot, request):
        # A worker holds only the item carrying its own live attempt (D-P3-5).
        return not any(
            attempt.live and attempt.item_id == item.item_id and attempt.worker_launch_id == launch
            for attempt in (snapshot.attempts or {}).values()
        )
    return False


def _observe_source(snapshot: Snapshot, request: Pending, intent: ObserveSource) -> Applied:
    # A github: generation is a reading time. A future stored reading must not block later ones.
    key, generation, received = intent.source_key, intent.source_generation, request.received_at
    old = snapshot.sources.get(key)
    ceiling = received + GITHUB_CLOCK_SKEW_MS
    github_key = key.startswith(GITHUB_SOURCE_PREFIX)
    if github_key and generation > ceiling:
        return Applied(request, reason="stale_generation")
    if (
        old is not None
        and generation <= old.generation
        and not (github_key and old.generation > ceiling)
    ):
        return Applied(request, reason="stale_generation")
    github = old.github if old is not None else None
    if intent.facts is not None:
        github = GitHubRecord(generation, generation, intent.facts)
    elif intent.unchanged_since is not None:
        if github is None or intent.unchanged_since != github.facts_generation:
            return Applied(request, reason="stale_generation")
        github = replace(github, confirmed_generation=generation)
    elif github is not None:
        github = replace(github, confirmed_generation=None)
    observed_at = min(generation, received) if intent.confirms_github else received
    snapshot.sources[key] = Source(generation, intent.source_health, observed_at, github)
    return Applied(request)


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
        created = Item(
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
        inherited = _inherited(snapshot, request, created)
        snapshot.items[intent.key] = inherited or created
        return Applied(request, item_id, approved=(inherited,) if inherited else ())
    if isinstance(intent, Approve):
        return _approve(plan, request, intent, now)
    if isinstance(intent, ObserveSource):
        return _observe_source(snapshot, request, intent)
    if isinstance(intent, (ObserveAttempt, CloseAttempt)):
        return _apply_attempt(plan, request, intent, now)
    if isinstance(intent, Accept):
        item = next(
            (item for item in snapshot.items.values() if item.item_id == intent.item_id), None
        )
    elif isinstance(intent, (BindConductor, ClearConductor, Start)):
        # Binding requests are planned apart and start never queues; neither reaches here.
        return Applied(request, reason="invalid_intent")
    else:
        item = snapshot.items.get(intent.key)
    if item is None:
        return Applied(request, reason="unknown_item")
    item_id = item.item_id
    if _final(plan, item):
        return Applied(request, item_id, "item_final")
    if _not_own_item(snapshot, request, item):
        return Applied(request, item_id, "not_own_item")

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
        if intent.on.startswith("item:"):
            target = snapshot.items.get(intent.on.removeprefix("item:"))
            if target is None or target.item_id == item_id:
                return Applied(request, item_id, "invalid_hold_target")
            target_id = target.item_id
        else:
            returns_at = now + DAY_MS * (intent.return_days or 7)
        snapshot.holds[request.request_id] = Hold(
            request.request_id,
            item_id,
            intent.who,
            intent.ask,
            target_id,
            request.principal.identity,
            now,
            returns_at,
            ref=intent.on if intent.on != "none" and target_id is None else None,
            filed_at=request.received_at,
        )
    elif isinstance(intent, Release):
        hold = snapshot.holds.get(intent.hold_id)
        if hold is None or hold.item_id != item_id or hold.closed_at is not None:
            return Applied(request, item_id, "unknown_hold")
        if request.principal != LOCAL_OPERATOR and (
            request.principal.identity != hold.created_by
            or (plan.operator_user_holds and hold.who == "user")
        ):
            return Applied(request, item_id, "hold_refused")
        snapshot.holds[hold.hold_id] = replace(hold, closed_at=now)
    return Applied(request, item_id)


def live_attempt(attempts: dict[str, Attempt], item_id: str) -> Attempt | None:
    return next((a for a in attempts.values() if a.live and a.item_id == item_id), None)


def close_attempt(attempt: Attempt, reason: str, now: int) -> Attempt:
    return replace(
        attempt, status="closed", closed_at=now, close_reason=reason, version=attempt.version + 1
    )


def _same_ref(attempt: Attempt, intent: ObserveAttempt) -> bool:
    return attempt.kind == "external" and (attempt.source_key, attempt.external_ref) == (
        intent.source_key,
        intent.external_ref,
    )


def _apply_attempt(
    plan: Plan, request: Pending, intent: ObserveAttempt | CloseAttempt, now: int
) -> Applied:
    snapshot = plan.snapshot
    attempts = snapshot.attempts
    if attempts is None:
        return Applied(request, reason="invalid_intent")
    item = snapshot.items.get(intent.key)
    if item is None:
        return Applied(request, reason="unknown_item")
    item_id = item.item_id
    if isinstance(intent, CloseAttempt):
        if _final(plan, item):
            return Applied(request, item_id, "item_final")
        attempt = attempts.get(intent.attempt_id)
        if attempt is None or attempt.item_id != item_id:
            return Applied(request, item_id, "unknown_attempt")
        if not attempt.live:
            return Applied(request, item_id, "attempt_closed")
        # A verified live worker. Closing it would offer the item for a second dispatch.
        if attempt.kind == "task" and attempt.status == "active":
            return Applied(request, item_id, "attempt_active")
        attempts[attempt.attempt_id] = close_attempt(attempt, "operator_closed", now)
        return Applied(request, item_id)

    source = snapshot.sources.get(intent.source_key)
    if source is None or source.generation != intent.source_generation:
        return Applied(request, item_id, "stale_generation")
    if source.health != "healthy":
        return Applied(request, item_id, "source_degraded")
    if _final(plan, item):
        return Applied(request, item_id, "item_final")
    live = live_attempt(attempts, item_id)
    same = live if live is not None and _same_ref(live, intent) else None
    if intent.observation == "closed":
        if same is None:
            return Applied(request, item_id, "unknown_attempt")
        attempts[same.attempt_id] = close_attempt(same, "external_closed", now)
        return Applied(request, item_id)
    expires_at = request.received_at + snapshot.external_ttl_ms
    if same is not None:
        attempts[same.attempt_id] = replace(
            same,
            status="active",
            status_reason=None,
            source_generation=intent.source_generation,
            observed_at=request.received_at,
            expires_at=expires_at,
            version=same.version + 1,
        )
        return Applied(request, item_id)
    # One live attempt per item, and one live item per (source, ref).
    if live is not None or any(a.live and _same_ref(a, intent) for a in attempts.values()):
        return Applied(request, item_id, "attempt_live")
    prior = snapshot.projections.get(item_id)
    attempts[request.request_id] = Attempt(
        attempt_id=request.request_id,
        item_id=item_id,
        kind="external",
        status="active",
        opened_by="external",
        weight=item.weight,
        actor=request.principal.identity,
        trust=request.principal.trust,
        opened_at=now,
        source_key=intent.source_key,
        external_ref=intent.external_ref,
        source_generation=intent.source_generation,
        observed_at=request.received_at,
        expires_at=expires_at,
        ready_since_at_open=prior.ready_since if prior is not None else None,
        episode_id_at_open=prior.episode_id if prior is not None else None,
    )
    return Applied(request, item_id)


def plan_requests(snapshot: Snapshot, now: int, *, operator_user_holds: bool = False) -> Plan:
    plan = Plan(deepcopy(snapshot), [], set(), operator_user_holds=operator_user_holds)
    for request in snapshot.pending:
        if isinstance(request.intent, (BindConductor, ClearConductor)):
            plan.bindings.append(request)
            # reconcile applies it after the items are saved. Until then no conductor is bound
            # for the requests after it, so a cleared or replaced launch inherits nothing.
            plan.snapshot.conductor_launch = None
            continue
        plan.outcomes.append(_apply(plan, request, now))
    return plan
