"""Project a fenced request batch and its authoritative facts in one transaction."""

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import replace
from typing import Any, Literal, cast
from uuid import uuid4

from cli_agent_orchestrator.services.done_checks import CI_GREEN
from cli_agent_orchestrator.services.done_checks import git as git_facts

from . import conductor, facts, history, requests, store, tasks
from .models import (
    EPISODE_GRACE_MS,
    ITEM_FINAL,
    LOCAL_OPERATOR,
    Accept,
    Add,
    Approve,
    Attempt,
    Hold,
    Item,
    ObserveSource,
    Principal,
    Projection,
    Result,
    Rule,
    Snapshot,
    State,
)

# Principal.trust's values.
Trust = Literal["advisory", "authenticated", "system"]


def _available(snapshot: Snapshot, item: Item, now: int) -> bool:
    if item.source_key is None:
        return True
    source = snapshot.sources.get(item.source_key)
    return source is not None and source.available(now)


def prepare_facts(
    plan: requests.Plan, now: int, budget: git_facts.GitBudget
) -> tuple[dict[str, Any], dict[str, set[str] | None]]:
    """Read the facts of every open approved check. A git leaf read after ``budget`` is spent is
    unknown.

    The second mapping has every open approved item by key: the reason codes of its unknown git
    reads, empty when none was unknown, or None when its check wasn't read.
    """
    snapshot = plan.snapshot
    observations = {}
    pull_requests = facts.github_prs(snapshot.sources, now)
    git_unknown: dict[str, set[str] | None] = {}
    for item in snapshot.items.values():
        projection = snapshot.projections.get(item.item_id)
        if (
            item.approved_at is None
            or item.item_id in plan.cancelled
            or (projection is not None and projection.state in ITEM_FINAL)
        ):
            continue
        git_unknown[item.key] = None
        if item.check is not None and facts.frozen_check_is_valid(
            item.check, item.check_hash, snapshot.workplace.root
        ):
            available = _available(snapshot, item, now)
            with git_facts.collect_unknown_reasons() as reasons:
                observations[item.item_id] = facts.read_check(
                    item.check, snapshot.workplace, available, budget, pull_requests=pull_requests
                )
            if available:
                git_unknown[item.key] = reasons
    return observations, git_unknown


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
                """INSERT INTO backlog_holds
                       (workplace, hold_id, item_id, who, ask, referenced_item_id,
                        created_by, created_at, returns_at, closed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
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
        previous = original.sources.get(key)
        if source != previous:
            connection.execute(
                """INSERT INTO backlog_sources VALUES (?,?,?,?,?)
                   ON CONFLICT (workplace,source_key) DO UPDATE SET generation=excluded.generation,
                     health=excluded.health, observed_at=excluded.observed_at""",
                (workplace, key, source.generation, source.health, source.observed_at),
            )
        github = source.github
        if github is not None and (previous is None or github != previous.github):
            connection.execute(
                """INSERT INTO backlog_github_facts VALUES (?,?,?,?,?)
                   ON CONFLICT (workplace,source_key) DO UPDATE SET
                     facts_generation=excluded.facts_generation,
                     confirmed_generation=excluded.confirmed_generation, facts=excluded.facts""",
                (
                    workplace,
                    key,
                    github.facts_generation,
                    github.confirmed_generation,
                    # 2.8.0 must be able to read this row, so the newer field is kept apart.
                    github.facts.model_dump_json(
                        exclude_none=True, exclude={"prs": {"__all__": {"changes_requested_at"}}}
                    ),
                ),
            )
            requested = {
                entry.pr: entry.changes_requested_at
                for entry in github.facts.prs
                if entry.changes_requested_at is not None
            }
            connection.execute(
                """INSERT INTO backlog_github_change_requests VALUES (?,?,?,?)
                   ON CONFLICT (workplace,source_key) DO UPDATE SET
                     facts_generation=excluded.facts_generation,
                     requested_at=excluded.requested_at""",
                (workplace, key, github.facts_generation, json.dumps(requested)),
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
        for item in outcome.approved:
            # Inherited: the group receipt's stored actor and trust approved it. Group approvals
            # are the local operator's alone, so the trust is the operator approval's `advisory`.
            trust = cast(Trust, item.approval_trust)
            history.record(
                connection,
                workplace,
                now,
                "approved",
                item_id=item.item_id,
                actor=Principal(str(item.approved_by), trust, "http"),
                mirror=mirror,
                request_id=request.request_id,
                check_hash=item.check_hash,
                via="inherited",
                trust=trust,
            )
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
    item: Item,
    valid: bool,
    degraded: bool,
    dependencies: tuple[str, ...],
    holds: tuple[str, ...],
    attempt: Attempt | None = None,
    conflict: bool = False,
) -> tuple[State, Rule]:
    if item.approved_at is not None and not valid:
        return "unknown", "invalid_check"
    if degraded:
        return "unknown", "source_unavailable"
    # The attempt slot: after source health, before dependencies, park, holds and approval.
    if attempt is not None:
        return store.attempt_rule(attempt, conflict)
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


save_projection = _save_projection


def _reconcile_external(snapshot: Snapshot, now: int) -> None:
    """External attempts go active -> stale. Only a renewal or a close brings them back."""
    attempts = snapshot.attempts or {}
    for attempt_id, attempt in attempts.items():
        if not attempt.live or attempt.kind != "external" or attempt.status != "active":
            continue
        source = snapshot.sources.get(attempt.source_key or "")
        if attempt.expires_at is None or now >= attempt.expires_at:
            reason = "ttl_expired"
        elif source is None or not source.available(now):
            reason = "source_unavailable"
        else:
            continue
        attempts[attempt_id] = replace(
            attempt, status="stale", status_reason=reason, version=attempt.version + 1
        )


def _ref_digest(workplace: str, attempt: Attempt) -> str:
    text = requests.canonical(
        ["backlog-external-ref-v1", workplace, attempt.source_key, attempt.external_ref]
    )
    return hashlib.sha256(text.encode()).hexdigest()


_ATTEMPT_COLUMNS = (
    "workplace",
    "attempt_id",
    "item_id",
    "request_id",
    "kind",
    "status",
    "opened_by",
    "weight",
    "actor",
    "trust",
    "task_id",
    "task_check_hash",
    "assignment_id",
    "assigned_at",
    "worker_launch_id",
    "verified_launch",
    "conductor_launch_id",
    "reserved_until",
    "activated_at",
    "source_key",
    "external_ref",
    "source_generation",
    "opened_at",
    "observed_at",
    "expires_at",
    "closed_at",
    "status_reason",
    "close_reason",
    "ready_since_at_open",
    "episode_id_at_open",
    "version",
)
# task_id is written only by the start route's insert and link, never from a snapshot.
_ATTEMPT_UPDATES = (
    "status",
    "assignment_id",
    "assigned_at",
    "worker_launch_id",
    "verified_launch",
    "activated_at",
    "source_generation",
    "observed_at",
    "expires_at",
    "closed_at",
    "status_reason",
    "close_reason",
    "version",
)


def _save_attempts(
    connection: sqlite3.Connection,
    original: Snapshot,
    snapshot: Snapshot,
    now: int,
    *,
    mirror: bool,
) -> bool:
    if snapshot.attempts is None:
        return False
    workplace = snapshot.workplace.slug
    before = original.attempts or {}
    changed = [a for key, a in snapshot.attempts.items() if before.get(key) != a]
    # Closes first, so a close and a new open on one item fit the one-live-attempt index.
    changed.sort(key=lambda a: (a.attempt_id not in before, a.attempt_id))
    for attempt in changed:
        values = {
            "workplace": workplace,
            "request_id": attempt.request_id or attempt.attempt_id,
            **{
                column: getattr(attempt, column)
                for column in _ATTEMPT_COLUMNS
                if column not in ("workplace", "request_id")
            },
        }
        connection.execute(
            f"""INSERT INTO backlog_attempts ({",".join(_ATTEMPT_COLUMNS)})
                VALUES ({",".join("?" for _ in _ATTEMPT_COLUMNS)})
                ON CONFLICT (workplace, attempt_id) DO UPDATE SET
                {", ".join(f"{column}=excluded.{column}" for column in _ATTEMPT_UPDATES)}""",
            tuple(values[column] for column in _ATTEMPT_COLUMNS),
        )
        old = before.get(attempt.attempt_id)

        def record(suffix: str, **metadata: Any) -> None:
            history.record(
                connection,
                workplace,
                now,
                suffix,
                mirror=mirror,
                item_id=attempt.item_id,
                attempt_id=attempt.attempt_id,
                **metadata,
            )

        if (
            attempt.kind == "external"
            and attempt.observed_at is not None
            and (old is None or old.observed_at != attempt.observed_at)
        ):
            record(
                "attempt_observed",
                generation=attempt.source_generation,
                expires_at=attempt.expires_at,
                external_ref_digest=_ref_digest(workplace, attempt),
            )
        if attempt.status == "stale" and (old is None or old.status != "stale"):
            record("attempt_stale", status_reason=attempt.status_reason)
        if attempt.kind == "task":
            _record_task_change(record, old, attempt)
        if not attempt.live:
            record(
                "attempt_closed",
                close_reason=attempt.close_reason,
                duration_ms=max(0, now - attempt.opened_at),
            )
    return bool(changed)


def _record_task_change(record: Any, old: Attempt | None, attempt: Attempt) -> None:
    if attempt.status == "active" and (old is None or old.status != "active"):
        record(
            "attempt_activated",
            task_id=attempt.task_id,
            assignment_id=attempt.assignment_id,
            worker_launch_id=attempt.worker_launch_id,
            opened_by=attempt.opened_by,
        )
    if attempt.status == "unverified" and (
        old is None or (old.status, old.status_reason) != ("unverified", attempt.status_reason)
    ):
        record("attempt_unverified", status_reason=attempt.status_reason)
    if attempt.status == "delivered" and (old is None or old.status != "delivered"):
        record("attempt_delivered", task_id=attempt.task_id, assignment_id=attempt.assignment_id)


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


def _github_wait_rule(check: dict, observed: Any) -> Rule | None:
    pending = list(facts.pending_github(check, observed))
    ci = [fact for kind, fact in pending if kind == CI_GREEN and fact is not None]
    open_ci = {fact["ci"] for fact in ci if fact["state"] == "open"}
    own_failure = bool(open_ci & {"red", "incomplete"})
    if "red_shared" in open_ci and not own_failure:
        return "ci_repo_wide"
    if (pending and tasks.derived_check(check) is None) or (ci and not own_failure):
        return "github_pending"
    return None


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
    for hold_id, hold in snapshot.holds.items():
        if hold.closed_at is None and facts.github_wait_satisfied(hold, snapshot.sources, now):
            snapshot.holds[hold_id] = replace(hold, closed_at=now)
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

    attempts = snapshot.attempts
    conflicts: dict[str, tuple[str, str, str]] = {}
    if attempts is not None:
        _reconcile_external(snapshot, now)
        # Task, terminal, launch and binding rows are read here, after fence.check.
        tasks.reconcile(connection, attempts, now)
        replaced = conductor.reconcile(connection, workplace, plan.bindings, now, mirror=mirror)
        if replaced is not None:
            for attempt_id, attempt in attempts.items():
                if (
                    attempt.live
                    and attempt.status == "reserved"
                    and attempt.conductor_launch_id == replaced
                ):
                    attempts[attempt_id] = requests.close_attempt(attempt, "conductor_changed", now)
        # Completion comes first: a final latch closes the live attempt in the same commit.
        for attempt_id, attempt in attempts.items():
            if attempt.live and attempt.item_id in projections:
                attempts[attempt_id] = requests.close_attempt(attempt, "item_final", now)
        final = set(projections) | {
            item_id for item_id, value in snapshot.projections.items() if value.state in ITEM_FINAL
        }
        conflicts = tasks.late_assignments(connection, snapshot, attempts, final, now)
    live = {a.item_id: a for a in (attempts or {}).values() if a.live}
    done = {item_id for item_id, value in projections.items() if value.state == "done"}
    holds_by_item: dict[str, list[Hold]] = defaultdict(list)
    for hold in sorted(snapshot.holds.values(), key=lambda hold: (hold.created_at, hold.hold_id)):
        holds_by_item[hold.item_id].append(hold)
    material = bool(plan.outcomes or plan.bindings)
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
            current = live.get(item_id)
            state, rule = _open_rule(
                item,
                item_id in evaluated,
                degraded,
                dependencies,
                holds,
                current,
                item_id in conflicts,
            )
            if rule == "eligible" and item.check is not None:
                subject = facts.BacklogItemSubject(workplace, item_id, item.check_hash or "")
                observed = facts.with_acceptances(
                    connection, subject, item.check, observations[item_id]
                )
                if (waiting := _github_wait_rule(item.check, observed)) is not None:
                    state, rule = "waiting", waiting
            if rule == "attempt_conflict" and (prior is None or prior.rule != rule):
                live_id, closed_id, assignment_id = conflicts[item_id]
                history.record(
                    connection,
                    workplace,
                    now,
                    "attempt_conflict",
                    mirror=mirror,
                    item_id=item_id,
                    attempt_id=live_id,
                    conflicting_attempt_id=closed_id,
                    assignment_id=assignment_id,
                )
            ready_since, episode_id, suspended_at = _episode(
                prior,
                state,
                rule,
                bool(dependencies or holds or item.park_reason is not None or current),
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
    if _save_attempts(connection, original, snapshot, now, mirror=mirror):
        material = True
    return dict(Counter(value.state for value in projections.values())), material
