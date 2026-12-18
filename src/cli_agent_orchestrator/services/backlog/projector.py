"""Project a fenced request batch and its authoritative facts in one transaction."""

import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import replace
from typing import Any
from uuid import uuid4

from . import facts, history, requests
from .models import (
    EPISODE_GRACE_MS,
    ITEM_FINAL,
    LOCAL_OPERATOR,
    Accept,
    Add,
    Approve,
    Hold,
    Item,
    ObserveSource,
    Projection,
    Result,
    Rule,
    Snapshot,
    State,
)


def _available(snapshot: Snapshot, item: Item, now: int) -> bool:
    if item.source_key is None:
        return True
    source = snapshot.sources.get(item.source_key)
    return source is not None and source.available(now)


def prepare_facts(plan: requests.Plan, now: int) -> dict[str, Any]:
    snapshot = plan.snapshot
    observations = {}
    for item in snapshot.items.values():
        projection = snapshot.projections.get(item.item_id)
        if (
            item.approved_at is None
            or item.item_id in plan.cancelled
            or (projection is not None and projection.state in ITEM_FINAL)
        ):
            continue
        if item.check is not None and facts.frozen_check_is_valid(
            item.check, item.check_hash, snapshot.workplace.root
        ):
            observations[item.item_id] = facts.read_check(
                item.check, snapshot.workplace, _available(snapshot, item, now)
            )
    return observations


def _save_item(connection: sqlite3.Connection, workplace: str, item: Item) -> None:
    connection.execute(
        """INSERT INTO backlog_items
           (workplace,item_id,item_key,title,group_name,priority,weight,check_spec,check_hash,
            source_key,created_by,created_at,version,approved_at,approved_by,approval_trust,park_reason)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT (workplace,item_id) DO UPDATE SET
             priority=excluded.priority, weight=excluded.weight, check_spec=excluded.check_spec,
             check_hash=excluded.check_hash, version=excluded.version, approved_at=excluded.approved_at,
             approved_by=excluded.approved_by, approval_trust=excluded.approval_trust,
             park_reason=excluded.park_reason""",
        (
            workplace,
            item.item_id,
            item.key,
            item.title,
            item.group,
            item.priority,
            item.weight,
            requests.canonical(item.check) if item.check is not None else None,
            item.check_hash,
            item.source_key,
            item.created_by,
            item.created_at,
            item.version,
            item.approved_at,
            item.approved_by,
            item.approval_trust,
            item.park_reason,
        ),
    )


def _save_intent(
    connection: sqlite3.Connection,
    original: Snapshot,
    plan: requests.Plan,
    now: int,
    *,
    mirror: bool,
) -> None:
    snapshot = plan.snapshot
    workplace = snapshot.workplace.slug
    for key, item in snapshot.items.items():
        if item != original.items.get(key):
            _save_item(connection, workplace, item)
    for item_id, targets in snapshot.dependencies.items():
        old = original.dependencies.get(item_id, set())
        connection.executemany(
            "DELETE FROM backlog_dependencies WHERE workplace=? AND item_id=? AND prerequisite_id=?",
            ((workplace, item_id, target_id) for target_id in old - targets),
        )
        connection.executemany(
            "INSERT INTO backlog_dependencies VALUES (?,?,?)",
            ((workplace, item_id, target_id) for target_id in targets - old),
        )
    for hold_id, hold in snapshot.holds.items():
        if hold != original.holds.get(hold_id):
            connection.execute(
                """INSERT INTO backlog_holds VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT (workplace,hold_id) DO UPDATE SET closed_at=excluded.closed_at""",
                (
                    workplace,
                    hold_id,
                    hold.item_id,
                    hold.who,
                    hold.ask,
                    hold.referenced_item_id,
                    hold.created_by,
                    hold.created_at,
                    hold.returns_at,
                    hold.closed_at,
                ),
            )
    for key, source in snapshot.sources.items():
        if source != original.sources.get(key):
            connection.execute(
                """INSERT INTO backlog_sources VALUES (?,?,?,?,?)
                   ON CONFLICT (workplace,source_key) DO UPDATE SET generation=excluded.generation,
                     health=excluded.health, observed_at=excluded.observed_at""",
                (workplace, key, source.generation, source.health, source.observed_at),
            )
    for outcome in plan.outcomes:
        _save_outcome(connection, workplace, outcome, now, mirror=mirror)


def _save_outcome(
    connection: sqlite3.Connection,
    workplace: str,
    outcome: requests.Applied,
    now: int,
    *,
    mirror: bool,
) -> None:
    request = outcome.request
    intent = request.intent
    item_id = outcome.item_id
    status = "rejected" if outcome.reason is not None else "applied"
    connection.execute(
        """INSERT INTO backlog_request_outcomes
           (workplace,request_id,status,reason,item_id,applied_at) VALUES (?,?,?,?,?,?)""",
        (workplace, request.request_id, status, outcome.reason, item_id, now),
    )

    def record(suffix: str, subject: str | None = item_id, **metadata: Any) -> None:
        history.record(
            connection,
            workplace,
            now,
            suffix,
            item_id=subject,
            actor=request.principal,
            mirror=mirror,
            **metadata,
        )

    record(
        "request_" + status,
        request_id=request.request_id,
        request_kind=intent.kind if intent is not None else "invalid",
        outcome=status,
        **({"reason": outcome.reason} if outcome.reason is not None else {}),
    )
    if outcome.reason is not None:
        return
    if isinstance(intent, Add):
        record("item_created", item_version=1)
    elif isinstance(intent, Approve):
        if intent.group is not None:
            connection.execute(
                """INSERT INTO backlog_group_approvals VALUES (?,?,?,?,?,?)
                   ON CONFLICT (workplace,group_name) DO UPDATE SET request_id=excluded.request_id,
                     approved_at=excluded.approved_at, actor=excluded.actor, trust=excluded.trust""",
                (
                    workplace,
                    intent.group,
                    request.request_id,
                    now,
                    request.principal.identity,
                    request.principal.trust,
                ),
            )
            record("approved", request_id=request.request_id, trust=request.principal.trust)
        for item in outcome.approved:
            record(
                "approved",
                item.item_id,
                request_id=request.request_id,
                check_hash=item.check_hash,
                trust=request.principal.trust,
            )
    elif isinstance(intent, Accept):
        inserted = connection.execute(
            """INSERT OR IGNORE INTO backlog_acceptances
               (workplace,item_id,check_hash,who,channel,trust,accepted_at) VALUES (?,?,?,?,?,?,?)""",
            (
                workplace,
                item_id,
                intent.check_hash,
                LOCAL_OPERATOR.identity,
                request.principal.channel,
                request.principal.trust,
                now,
            ),
        )
        if inserted.rowcount:
            record(
                "accepted",
                request_id=request.request_id,
                check_hash=intent.check_hash,
                trust=request.principal.trust,
            )
    elif isinstance(intent, ObserveSource):
        record("source_observed", generation=intent.source_generation, health=intent.source_health)


def _hold_blockers(
    holds: list[Hold], done: set[str], now: int
) -> tuple[tuple[str, ...], str | None]:
    active = []
    returned = []
    for hold in holds:
        if hold.closed_at is not None or hold.referenced_item_id in done:
            continue
        if hold.returns_at is not None and now >= hold.returns_at and hold.who != "user":
            returned.append(hold.hold_id)
        else:
            active.append(hold.hold_id)
    return tuple(active), returned[0] if returned else None


def _open_rule(
    item: Item, valid: bool, degraded: bool, dependencies: tuple[str, ...], holds: tuple[str, ...]
) -> tuple[State, Rule]:
    if item.approved_at is not None and not valid:
        return "unknown", "invalid_check"
    if degraded:
        return "unknown", "source_unavailable"
    if dependencies:
        return "queued", "dependency_pending"
    if item.park_reason is not None:
        return "queued", "parked"
    if holds:
        return "waiting", "active_hold"
    if item.approved_at is None:
        return "waiting", "approval_required"
    return "ready", "eligible"


def _episode(
    prior: Projection | None,
    state: State,
    rule: Rule,
    blocked: bool,
    now: int,
) -> tuple[int | None, str | None, int | None]:
    continuous = (
        prior is not None
        and prior.episode_id is not None
        and (prior.suspended_at is None or now < prior.suspended_at + EPISODE_GRACE_MS)
    )
    if state == "ready":
        if continuous and prior is not None:
            return prior.ready_since, prior.episode_id, None
        return now, str(uuid4()), None
    if rule == "source_unavailable" and not blocked and continuous and prior is not None:
        return prior.ready_since, prior.episode_id, prior.suspended_at or now
    return None, None, None


def _save_projection(
    connection: sqlite3.Connection, workplace: str, item: Item, projection: Projection, now: int
) -> None:
    connection.execute(
        """INSERT INTO backlog_projection
           (workplace,item_id,state,rule,priority,ready_since,episode_id,suspended_at,done_at,
            cancelled_at,check_result,check_event_id,dependency_ids,hold_ids,recheck_hold_id,computed_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT (workplace,item_id) DO UPDATE SET
             state=excluded.state, rule=excluded.rule, priority=excluded.priority,
             ready_since=excluded.ready_since, episode_id=excluded.episode_id,
             suspended_at=excluded.suspended_at, done_at=excluded.done_at,
             cancelled_at=excluded.cancelled_at, check_result=excluded.check_result,
             check_event_id=excluded.check_event_id, dependency_ids=excluded.dependency_ids,
             hold_ids=excluded.hold_ids, recheck_hold_id=excluded.recheck_hold_id,
             computed_at=excluded.computed_at""",
        (
            workplace,
            item.item_id,
            projection.state,
            projection.rule,
            item.priority,
            projection.ready_since,
            projection.episode_id,
            projection.suspended_at,
            projection.done_at,
            projection.cancelled_at,
            projection.check_result,
            projection.check_event_id,
            requests.canonical(projection.dependency_ids),
            requests.canonical(projection.hold_ids),
            projection.recheck_hold_id,
            now,
        ),
    )


def _unchanged_check_event(
    connection: sqlite3.Connection,
    workplace: str,
    prior: Projection | None,
    result: Result,
    check_hash: str,
    counts: dict[str, int],
) -> str | None:
    """Return the prior check_evaluated event id when this evaluation repeats it exactly."""
    if prior is None or prior.check_event_id is None or prior.check_result != result:
        return None
    row = connection.execute(
        """SELECT payload FROM backlog_history
           WHERE workplace=? AND event_id=? AND kind='backlog.check_evaluated'""",
        (workplace, prior.check_event_id),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(row[0])
    if (payload.get("result"), payload.get("check_hash"), payload.get("leaf_counts")) != (
        result,
        check_hash,
        counts,
    ):
        return None
    return prior.check_event_id


def project(
    connection: sqlite3.Connection,
    original: Snapshot,
    plan: requests.Plan,
    observations: dict[str, Any],
    now: int,
    *,
    mirror: bool,
) -> tuple[dict[State, int], bool]:
    snapshot = plan.snapshot
    workplace = snapshot.workplace.slug
    _save_intent(connection, original, plan, now, mirror=mirror)
    by_id = {item.item_id: item for item in snapshot.items.values()}
    projections = {
        item_id: value
        for item_id, value in snapshot.projections.items()
        if value.state in ITEM_FINAL
    }
    evaluated: dict[str, tuple[Result, str, bool]] = {}
    # Final latches are independent across items. Build that set before reading any start gate.
    for item_id, item in by_id.items():
        if item_id in projections:
            continue
        if item_id in plan.cancelled:
            projections[item_id] = Projection("cancelled", "cancelled", cancelled_at=now)
            continue
        if item_id not in observations or item.check is None or item.check_hash is None:
            continue
        available = _available(snapshot, item, now)
        subject = facts.BacklogItemSubject(workplace, item_id, item.check_hash)
        result, counts, missing = facts.evaluate(
            connection,
            subject,
            item.check,
            observations[item_id],
            source_available=available,
        )
        event_id = _unchanged_check_event(
            connection,
            workplace,
            snapshot.projections.get(item_id),
            result,
            item.check_hash,
            counts,
        ) or history.record(
            connection,
            workplace,
            now,
            "check_evaluated",
            mirror=mirror,
            item_id=item_id,
            result=result,
            check_hash=item.check_hash,
            leaf_counts=counts,
        )
        evaluated[item_id] = (result, event_id, missing)
        if result == "pass":
            projections[item_id] = Projection(
                "done",
                "check_passed",
                done_at=now,
                check_result=result,
                check_event_id=event_id,
            )

    done = {item_id for item_id, value in projections.items() if value.state == "done"}
    holds_by_item: dict[str, list[Hold]] = defaultdict(list)
    for hold in sorted(snapshot.holds.values(), key=lambda hold: (hold.created_at, hold.hold_id)):
        holds_by_item[hold.item_id].append(hold)
    material = bool(plan.outcomes)
    for item_id, item in by_id.items():
        prior = snapshot.projections.get(item_id)
        if prior is not None and prior.state in ITEM_FINAL:
            continue
        projection = projections.get(item_id)
        if projection is None:
            dependencies = tuple(
                sorted(
                    snapshot.dependencies.get(item_id, set()) - done,
                    key=lambda dependency_id: by_id[dependency_id].key,
                )
            )
            holds, returned = _hold_blockers(holds_by_item[item_id], done, now)
            latest_result, checked_event, missing = evaluated.get(item_id, (None, None, False))
            degraded = missing or not _available(snapshot, item, now)
            state, rule = _open_rule(item, item_id in evaluated, degraded, dependencies, holds)
            ready_since, episode_id, suspended_at = _episode(
                prior,
                state,
                rule,
                bool(dependencies or holds or item.park_reason is not None),
                now,
            )
            projection = Projection(
                state,
                rule,
                ready_since,
                episode_id,
                suspended_at,
                check_result=latest_result,
                check_event_id=checked_event,
                dependency_ids=dependencies,
                hold_ids=holds,
                recheck_hold_id=returned if state == "ready" else None,
            )
            projections[item_id] = projection
        if prior is None or prior != replace(projection, check_event_id=prior.check_event_id):
            material = True
        if prior is None or (prior.state, prior.rule, prior.episode_id) != (
            projection.state,
            projection.rule,
            projection.episode_id,
        ):
            history.record(
                connection,
                workplace,
                now,
                "state_changed",
                mirror=mirror,
                item_id=item_id,
                previous=prior.state if prior else None,
                state=projection.state,
                rule=projection.rule,
                episode_id=projection.episode_id,
                ready_since=projection.ready_since,
            )
        if projection.state == "done":
            history.record(
                connection,
                workplace,
                now,
                "done",
                mirror=mirror,
                item_id=item_id,
                done_at=now,
                check_hash=item.check_hash,
            )
        _save_projection(connection, workplace, item, projection, now)
    return dict(Counter(value.state for value in projections.values())), material
