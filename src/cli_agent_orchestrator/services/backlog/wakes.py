"""Slice 3: the wake rule, the pass, the claim, the message, the ledger, late items and status.

Two paths deliver. The conductor's Stop hook asks for ready work when a turn ends (§4), and with
``backlog.wake.message`` on, a pass stores one inbox message for an idle conductor (§3). The pass
and the claim write only the wake tables and their events, never an item, projection, attempt or
request row, and never bump ``input_revision``. The inbox's rows are written only by its own
functions, with no transaction open here: they use their own session on the same file.
"""

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from cli_agent_orchestrator.services.done_checks import CI_GREEN, GITHUB_KINDS, evaluate_facts
from cli_agent_orchestrator.utils.backlog_mode import wakes_active

from . import conductor, facts, history, requests, store, tasks
from .migration import connect
from .models import (
    SOURCE_TTL_MS,
    BindConductor,
    ClearConductor,
    GitHubPullRequest,
    LateReason,
    SkipReason,
    parse_github_wait,
)

logger = logging.getLogger(__name__)

# A row whose status or path this binary doesn't know (a newer binary wrote it) counts for nobody.
STATUSES = (
    "dry_run",
    "claimed",
    "enqueuing",
    "queued",
    "pasted",
    "failed",
    "withdrawn",
    "orphaned",
    "lost",
)
PATHS = ("message", "stop_hook", "dry_run")
# The claim's waits, for the workplace lock and for the database, fit the hook's 3 s together.
CLAIM_WAIT_SECONDS = 0.5
# The inbox marks a message delivered before it types it, and may put it back.
PASTE_SETTLE_MS = 30_000
MAX_STALE_WITHDRAWALS = 3
MAX_FAILURES = 3
# While `failing`, one message this often finds out whether the conductor can be reached again.
PROBE_MS = 3_600_000
# An item that had all its wakes is named again this often, so that none is forgotten. It is as long
# as the longest spacing a user can choose.
REMIND_MS = 86_400_000
# Something that came back is told once. A wake that never arrived is tried again, up to this often.
MAX_TRIES = 3
# Kept in the inbox row, so a crash after a withdrawal still reads as one.
WITHDRAWN = "withdrawn by the backlog"
WITHDRAWN_STALE = "withdrawn by the backlog: not typed in time"


@dataclass(frozen=True)
class WakeSettings:
    """The startup snapshot of the wake settings. Edits take effect at a restart."""

    mode: str
    reason: str | None = None
    max_per_episode: int = 3
    spacing_ms: int = 1_800_000
    min_interval_ms: int = 300_000
    max_items: int = 3
    late_ready_ms: int = 21_600_000
    message: bool = False
    needs_you_feed: bool = False

    @property
    def sends(self) -> bool:
        """Whether a pass stores messages. Without it nothing below reads or writes the inbox."""
        return self.mode == "on" and self.message

    @property
    def active(self) -> bool:
        return wakes_active(self.mode)

    @property
    def simulated(self) -> bool:
        return self.mode == "dry_run"

    @classmethod
    def from_numbers(cls, numbers: dict) -> "WakeSettings":
        mode = numbers["wake_mode"]
        if not wakes_active(mode):
            return cls(mode, numbers["wake_reason"])
        return cls(
            mode,
            numbers["wake_reason"],
            numbers["wake_max_per_episode"],
            numbers["wake_spacing_seconds"] * 1000,
            numbers["wake_min_interval_seconds"] * 1000,
            numbers["wake_max_items"],
            numbers["wake_late_ready_hours"] * 3_600_000,
            numbers.get("wake_message") is True,
            numbers["wake_needs_you_feed"],
        )


# ------------------------------------------------------------------ the rule (§2.1)


@dataclass
class Candidate:
    """A ready or near-ready item, with its first failing gate once evaluated."""

    item_id: str
    key: str
    weight: str
    priority: int
    state: str
    rule: str
    ready_since: int | None
    episode_id: str | None
    computed_at: int
    check: Any
    source_key: str | None
    title: str
    # Why it came back, for an item that waits for its pull request. None for ready work.
    returned: str | None = None
    # Whether a wake for what came back arrived, or may still arrive.
    told: bool = False
    count: int = 0
    last: int | None = None
    late: str | None = None
    decision: str = "not_ready"
    ready_before_counts: bool = False


def conductor_gate(connection: sqlite3.Connection, slug: str) -> tuple[str, int | None]:
    """`live` with the bound launch, else `unbound`, `ended` or `missing`; the one address seam.

    `live` is 2c's `live_binding`: the stored `observed` is `live` and `launch_live` still holds.
    A bind or clear that is still pending counts as no bound conductor, as 2c's request planner
    treats it, so the preview, status and a later claim agree with the next pass.
    """
    if _binding_pending(connection, slug):
        return "unbound", None
    row = conductor.binding_row(connection, slug)
    if row is None:
        return "unbound", None
    launch = conductor.live_binding(connection, slug)
    if launch is not None:
        return "live", launch
    if row["observed"] != "live":
        return str(row["observed"]), None
    seen = conductor.observe(connection, row["launch_id"], row["terminal_id"])
    return ("missing" if seen == "live" else seen), None


def _binding_pending(connection: sqlite3.Connection, slug: str) -> bool:
    return any(
        isinstance(entry.intent, (BindConductor, ClearConductor))
        for entry in requests.pending(connection, slug, apply_attempts=True)
    )


def _workplace_row(connection: sqlite3.Connection, slug: str) -> dict[str, Any]:
    row = connection.execute(
        "SELECT * FROM backlog_wake_workplace WHERE workplace=?", (slug,)
    ).fetchone()
    if row is not None:
        return dict(row)
    return {
        "workplace": slug,
        "unbound_since": None,
        "last_real_wake_at": None,
        "last_real_wake_launch_id": None,
        "dry_run_last_wake_at": None,
        "last_skip_reason": None,
        "last_change_at": None,
        "message_path": "ok",
        "consecutive_failures": 0,
        "stale_withdrawals": 0,
    }


def _ended(leaf: dict, pr: GitHubPullRequest | None) -> bool:
    """Whether the pull request is over and its leaf can't pass any more.

    After a merge, checks that still run can pass.
    """
    if pr is None or pr.state == "open":
        return False
    if evaluate_facts(leaf, facts.github_observation(leaf, pr)) == "pass":
        return False
    return pr.state == "closed" or leaf["kind"] != CI_GREEN or pr.ci not in (None, "pending")


def _stuck(check: dict, pull_requests: dict[tuple[str, int], GitHubPullRequest]) -> bool | None:
    """Whether ended pull requests keep the check from passing. None when it names none.

    In an `any`, one that can still pass is enough to wait for. Other leaves don't count there: a
    person or a file as the other way out is work for the workplace too.
    """
    if "kind" in check:
        if check["kind"] not in GITHUB_KINDS:
            return None
        return _ended(check, pull_requests.get((check["repo"], check["pr"])))
    operator, children = next(iter(check.items()))
    results = [result for child in children if (result := _stuck(child, pull_requests)) is not None]
    if not results:
        return None
    return any(results) if operator == "all" else all(results)


# An item under one of these rules can come back. With a live attempt or any other blocker it can't.
_WAITING = ("github_pending", "ci_repo_wide", "attempt_delivered", "active_hold")
# A fix-CI item under one of these rules tells the conductor about the failure, or a worker is on it.
_HANDLING = ("eligible", "attempt_reserved", "attempt_active", "attempt_external")
# The kinds of event. They're part of an event's id, so the note's other words are kept apart.
CHANGES_REQUESTED = "changes requested"
CHECK_FAILED = "a check failed"
CLOSED = "closed without a merge"
MERGED = "merged"


def _fixes_ci(check: dict) -> set[tuple[str, int]]:
    """The pull requests whose CI the check asks a worker to fix."""
    if tasks.derived_check(check) is None:
        return set()
    return {
        (leaf["repo"], leaf["pr"])
        for leaf in facts.github_leaves(check)
        if leaf["kind"] == CI_GREEN
    }


def _theirs(check: Any, pull_requests: dict[tuple[str, int], GitHubPullRequest]) -> bool:
    """Whether the check asks to fix only CI that somebody else has to fix."""
    fixes = _fixes_ci(check)
    return bool(fixes) and all(
        (pr := pull_requests.get(name)) is not None and pr.ours is False for name in fixes
    )


def _events(pr: GitHubPullRequest) -> list[tuple[str, str]]:
    """What gives the workplace the next step on an open pull request: the kind, and its own mark.

    Nothing does when somebody else has to fix it.
    """
    found = []
    if pr.state == "open" and pr.ours is not False:
        if pr.changes_requested_at is not None:
            found.append((CHANGES_REQUESTED, str(pr.changes_requested_at)))
        if pr.ci == "red":
            found.append((CHECK_FAILED, pr.head))
    return found


def _checked_events(
    check: dict, pull_requests: dict[tuple[str, int], GitHubPullRequest]
) -> dict[tuple[str, int], list[tuple[str, str]]]:
    """The events of each pull request that the item's own check still needs."""
    stuck = _stuck(check, pull_requests)
    found: dict[tuple[str, int], list[tuple[str, str]]] = {}
    for leaf in facts.github_leaves(check):
        name = leaf["repo"], leaf["pr"]
        pr = pull_requests.get(name)
        if pr is None or evaluate_facts(leaf, facts.github_observation(leaf, pr)) == "pass":
            continue
        found[name] = _events(pr)
        # Whoever it belongs to, a closed one leaves an item that can't finish.
        if stuck and (pr.ours is not False or pr.state == "closed") and _ended(leaf, pr):
            found[name].append((CLOSED if pr.state == "closed" else MERGED, pr.head))
    return found


def _held_events(pr: GitHubPullRequest, waits_for: str) -> list[tuple[str, str]]:
    """The events of a pull request that only a hold names.

    A hold on the merge ends with the pull request. One on a review doesn't, and none may come.
    """
    if pr.state == "open" or waits_for != "review" or pr.ours is False:
        return _events(pr)
    return [(MERGED if pr.state == "merged" else CLOSED, pr.head)]


def _closed_waits(
    connection: sqlite3.Connection,
    slug: str,
    pull_requests: dict[tuple[str, int], GitHubPullRequest],
) -> dict[tuple[str, str], str]:
    """The ready items whose hold on a merge ended because the pull request closed without one.

    That is the event they tell, and not ready work as well. Nothing waits for the pull request any
    more, so its facts may be gone: then the episode that was opened for it says so.
    """
    found = {}
    for hold in store.ended_waits(connection, slug):
        wait = parse_github_wait(hold["ref"])
        if wait is None or wait[0] != "pr" or wait[3] != "merged":
            continue
        label, pr = f"{wait[1]}#{wait[2]}", pull_requests.get(wait[1:3])
        episodes = []
        if pr is None:
            opened = connection.execute(
                """SELECT episode_id FROM backlog_wake_episodes
                   WHERE workplace=? AND item_id=? AND ready_since>=?""",
                (slug, hold["item_id"], hold["ready_since"]),
            )
            episodes = [row["episode_id"] for row in opened if _is_returned(row["episode_id"])]
        elif pr.state == "closed" and pr.ours is not False:
            episodes = [_event_id(label, CLOSED, pr.head)]
        found.update({(hold["item_id"], episode): f"{label}, {CLOSED}" for episode in episodes})
    return found


def _event_id(label: str, kind: str, mark: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"{label} {kind} {mark}"))


def returned_work(
    connection: sqlite3.Connection, slug: str, now: int
) -> dict[tuple[str, str], str]:
    """What came back to the workplace: why, by item and episode.

    An approved item comes back with a pull request that its check names, or that it only waits for
    with a hold. ``_events`` says when, and a pull request that ended comes back when the item's
    check can't pass any more, or as ``_closed_waits`` says. A blocker keeps the item quiet, and so
    does a hold, unless it waits for that pull request and not for the user.

    Where several items know of one event, a fix-CI item that can act tells a failed check, and the
    items whose check waits for the pull request tell the rest. A hold alone comes last, and only if
    no other open item has the pull request in its check: that item's own blockers count then. Of
    equal items all are returned, and ``evaluate`` takes one.

    The episode is made from the event, so the same event has the same count whenever it's read,
    after a rerun, a gap in the readings or a restart, and whichever item tells it.
    """
    pull_requests = facts.github_prs(store.load_sources(connection, slug), now)
    found = _closed_waits(connection, slug, pull_requests)
    if not pull_requests:
        return found
    named: set[tuple[str, int]] = set()
    handled: set[tuple[str, int]] = set()
    # By event: the items that could tell it, by what they know it from.
    tellers: dict[tuple[tuple[str, int], str, str], dict[str, list[str]]] = {}

    def tell(name: tuple[str, int], event: tuple[str, str], source: str, item_id: str) -> None:
        tellers.setdefault((name, *event), {}).setdefault(source, []).append(item_id)

    for row in connection.execute(
        """SELECT p.item_id, p.rule, p.hold_ids, p.dependency_ids, i.check_spec, i.approved_at,
                  i.park_reason
           FROM backlog_projection p JOIN backlog_items i
             ON i.workplace=p.workplace AND i.item_id=p.item_id
           WHERE p.workplace=? AND p.state NOT IN ('done','cancelled')
             AND i.check_spec IS NOT NULL""",
        (slug,),
    ).fetchall():
        check = json.loads(row["check_spec"])
        fixes = _fixes_ci(check)
        checked = {(leaf["repo"], leaf["pr"]) for leaf in facts.github_leaves(check)}
        named |= checked - fixes
        if row["rule"] in _HANDLING:
            handled |= fixes
        if (
            row["rule"] not in _WAITING
            or row["approved_at"] is None
            or row["park_reason"] is not None
            or row["dependency_ids"] != "[]"
        ):
            continue
        holds = store.hold_rows(connection, slug, tuple(json.loads(row["hold_ids"]))).values()
        waits = [(hold, parse_github_wait(hold["ref"])) for hold in holds]
        if any(hold["who"] == "user" or wait is None or wait[0] != "pr" for hold, wait in waits):
            continue
        for name, events in _checked_events(check, pull_requests).items():
            if all(wait is not None and wait[1:3] == name for _, wait in waits):
                for event in events:
                    tell(name, event, "fix" if name in fixes else "check", row["item_id"])
        if any(wait is None or wait[3] not in ("merged", "review") for _, wait in waits):
            continue
        for _, wait in waits:
            if wait is not None and wait[1:3] not in checked and wait[1:3] in pull_requests:
                for event in _held_events(pull_requests[wait[1:3]], wait[3]):
                    tell(wait[1:3], event, "hold", row["item_id"])

    for (name, kind, mark), known in tellers.items():
        if kind == CHECK_FAILED and name in handled:
            continue
        order = ["fix", "check"] if kind == CHECK_FAILED else ["check", "fix"]
        order += ["hold"] if name not in named else []
        source = next((source for source in order if source in known), None)
        if source is None:
            continue
        label, why = f"{name[0]}#{name[1]}", kind
        if kind == MERGED:
            still = "hold still waits for a review" if source == "hold" else "check doesn't pass"
            why = f"merged, but the {still}"
        for item_id in known[source]:
            found[item_id, _event_id(label, kind, mark)] = f"{label}, {why}"
    return found


def _is_returned(episode_id: str) -> bool:
    """Whether ``returned_work`` made the episode. The projection's own are random (version 4)."""
    try:
        return UUID(episode_id).version == 5
    except ValueError:
        return False


def candidates(
    connection: sqlite3.Connection, slug: str, settings: WakeSettings, now: int
) -> list[Candidate]:
    """Items in an open or suspended episode, with an active hold or returned, in wake order.

    The order is priority descending, then `ready_since` ascending, then the key's bytes.
    """
    found = []
    returned = returned_work(connection, slug, now)
    saved = _saved_wakes(connection, slug, settings) if returned else {}
    came_back: dict[str, list[str]] = {}
    for item_id, episode_id in returned:
        came_back.setdefault(item_id, []).append(episode_id)
    events = {episode_id for _, episode_id in returned}
    episodes = {
        (row["item_id"], row["episode_id"]): row
        for row in connection.execute(
            f"""SELECT item_id, episode_id, ready_since, wake_count, last_wake_at, dry_run_count,
                      dry_run_last_at, late_reason, dry_run_late_reason
               FROM backlog_wake_episodes
               WHERE workplace=? AND (closed_at IS NULL
                 OR episode_id IN ({",".join("?" for _ in events)}))""",
            (slug, *events),
        )
    }
    # Each mode reads its own columns: dry-run never touches a real count or time.
    prefix, when = ("dry_run_", "dry_run_last_at") if settings.simulated else ("", "last_wake_at")
    counter = "dry_run_count" if settings.simulated else "wake_count"
    rows = connection.execute(
        f"""SELECT p.item_id, p.state, p.rule, p.priority, p.ready_since, p.episode_id,
                  p.computed_at, i.item_key, i.weight, i.check_spec, i.source_key, i.title
           FROM backlog_projection p JOIN backlog_items i
             ON i.workplace=p.workplace AND i.item_id=p.item_id
           WHERE p.workplace=? AND (p.episode_id IS NOT NULL OR p.hold_ids!='[]'
             OR p.item_id IN ({",".join("?" for _ in came_back)}))""",
        (slug, *came_back),
    )
    for row, episode_id in (
        (row, episode_id)
        for row in rows
        for episode_id in (
            *came_back.get(row["item_id"], ()),
            *([row["episode_id"]] if row["episode_id"] or row["item_id"] not in came_back else ()),
        )
    ):
        candidate = Candidate(
            item_id=row["item_id"],
            key=row["item_key"],
            weight=row["weight"],
            priority=row["priority"],
            state=row["state"],
            rule=row["rule"],
            ready_since=row["ready_since"],
            episode_id=episode_id,
            computed_at=row["computed_at"],
            check=json.loads(row["check_spec"]) if row["check_spec"] is not None else None,
            source_key=row["source_key"],
            title=row["title"],
            returned=returned.get((row["item_id"], episode_id)),
        )
        counts = episodes.get((candidate.item_id, candidate.episode_id))
        if counts is not None:
            candidate.count, candidate.last = counts[counter], counts[when]
            candidate.late = counts[f"{prefix}late_reason"]
            if candidate.returned is not None:
                candidate.ready_since = counts["ready_since"]
        if candidate.returned is not None:
            candidate.count, candidate.told = saved.get(episode_id, (0, False))
            # The item that told it may be another one, or done by now.
            times = [e[when] for (_, event), e in episodes.items() if event == episode_id]
            candidate.last = max((at for at in times if at is not None), default=None)
        found.append(candidate)
    found.sort(
        key=lambda c: (
            -c.priority,
            c.ready_since if c.ready_since is not None else 2**63,
            c.key.encode(),
        )
    )
    return found


def _limit(candidate: Candidate, settings: WakeSettings) -> int:
    """How many wakes come at the normal pace, before the slow reminder."""
    if candidate.returned is None:
        return settings.max_per_episode
    return 1 if candidate.told else MAX_TRIES


def _saved_wakes(
    connection: sqlite3.Connection, slug: str, settings: WakeSettings
) -> dict[str, tuple[int, bool]]:
    """How many wakes each episode had, over all items, and whether one isn't known to have failed.

    Those that were taken back don't count, nor those that failed for an earlier launch.
    """
    path = "v.path='dry_run'" if settings.simulated else _COUNTED.format(launch="?")
    launch = () if settings.simulated else (conductor_gate(connection, slug)[1],)
    return {
        row["episode_id"]: (row["wakes"], bool(row["told"]))
        for row in connection.execute(
            f"""SELECT i.episode_id, COUNT(*) AS wakes,
                       MAX(v.status NOT IN ('failed','orphaned','lost')) AS told
                FROM backlog_wake_items i JOIN backlog_wakes v
                  ON v.workplace=i.workplace AND v.wake_id=i.wake_id
                WHERE i.workplace=? AND {path} GROUP BY i.episode_id""",
            (slug, *launch),
        )
    }


def _reminded(connection: sqlite3.Connection, slug: str, settings: WakeSettings, now: int) -> bool:
    """Whether a wake of the last 24 hours named something a day after the time before."""
    return (
        connection.execute(
            f"""SELECT 1 FROM backlog_wake_items i JOIN backlog_wakes w
                  ON w.workplace=i.workplace AND w.wake_id=i.wake_id
                WHERE i.workplace=? AND w.status!='withdrawn'
                  AND w.path{"=" if settings.simulated else "!="}'dry_run'
                  AND w.created_at>? AND w.created_at<=?
                  AND w.created_at-i.prior_last_wake_at>=?""",
            (slug, now - REMIND_MS, now, REMIND_MS),
        ).fetchone()
        is not None
    )


def evaluate(
    connection: sqlite3.Connection,
    slug: str,
    settings: WakeSettings,
    max_heavy: int,
    now: int,
    unseen: frozenset[tuple[str, int]] = frozenset(),
) -> tuple[list[Candidate], list[Candidate]]:
    """Gates 1-8 in order for every candidate, and the selection a pass would take now.

    Gates 1-6 are "ready before counts". Attempts and sources are read here, in the caller's
    transaction, so an attempt reserved or a source gone stale since the refresh is seen.
    ``unseen`` holds (item, last wake time) pairs that spacing doesn't count, for ``make_way``.
    """
    found = candidates(connection, slug, settings, now)
    live = {
        row[0]: row[1]
        for row in connection.execute(
            "SELECT item_id, status FROM backlog_attempts WHERE workplace=? AND closed_at IS NULL",
            (slug,),
        )
    }
    (heavy_live,) = connection.execute(
        """SELECT COUNT(*) FROM backlog_attempts
           WHERE workplace=? AND closed_at IS NULL AND weight='heavy'""",
        (slug,),
    ).fetchone()
    sources = store.load_sources(connection, slug)
    selection: list[Candidate] = []
    reminders: list[Candidate] = []
    heavy_taken = 0

    def take(candidate: Candidate, limit: int = settings.max_items) -> None:
        nonlocal heavy_taken
        heavy = candidate.weight == "heavy" and candidate.returned is None
        if heavy and max_heavy - heavy_live - heavy_taken <= 0:
            candidate.decision, candidate.ready_before_counts = "heavy_capacity", False
        # An item that came back for two reasons is named once in a wake, for one of them. An event
        # that two items wait for is told by the first.
        elif len(selection) < limit and all(
            candidate.item_id != other.item_id and candidate.episode_id != other.episode_id
            for other in selection
        ):
            selection.append(candidate)
            heavy_taken += heavy

    pull_requests = facts.github_prs(sources, now)
    came_back = {candidate.item_id for candidate in found if candidate.returned is not None}
    for candidate in found:
        source = sources.get(candidate.source_key) if candidate.source_key else None
        reason = None
        returned = candidate.returned is not None
        if not returned and (
            (candidate.state, candidate.rule) != ("ready", "eligible") or not candidate.episode_id
        ):
            reason = "not_ready"
        elif candidate.item_id in live and not (
            returned and live[candidate.item_id] == "delivered"
        ):
            reason = "attempt_live"
        elif not returned and tasks.derived_check(candidate.check) is None:
            reason = "no_worker_check"
        elif not returned and _theirs(candidate.check, pull_requests):
            reason = "not_ours"
        elif candidate.source_key is not None and (source is None or not source.available(now)):
            reason = "source_unavailable"
        elif now - candidate.computed_at >= SOURCE_TTL_MS:
            reason = "projection_stale"
        elif (
            not returned
            and candidate.weight == "heavy"
            and max_heavy - heavy_live - heavy_taken <= 0
        ):
            reason = "heavy_capacity"
        candidate.ready_before_counts = reason is None
        capped = candidate.count >= _limit(candidate, settings)
        if reason is None and not returned and candidate.item_id in came_back:
            # Its event tells it.
            reason = "episode_cap"
        elif reason is None and (candidate.item_id, candidate.last) not in unseen:
            if capped and candidate.last is None:
                reason = "episode_cap"
            elif _within(candidate.last, now, settings.spacing_ms):
                reason = "episode_cap" if capped else "spacing"
        candidate.decision = reason or "would_wake"
        if reason is None and capped:
            reminders.append(candidate)
        elif reason is None:
            take(candidate)
    # Once a day, one wake names all that had its wakes, after the fresh work. What doesn't fit the
    # text is the longest unnamed the next day.
    due = any(not _within(candidate.last, now, REMIND_MS) for candidate in reminders)
    if unseen or (due and not _reminded(connection, slug, settings, now)):
        for candidate in sorted(reminders, key=lambda c: c.last or 0):
            take(candidate, len(found))
    else:
        for candidate in reminders:
            candidate.decision = "episode_cap"
    return found, selection


def workplace_gate(
    settings: WakeSettings, gate: str, launch: int | None, row: dict[str, Any], now: int
) -> str | None:
    """The first closed workplace gate that both paths share, or None."""
    if not settings.active:
        return "mode_off"
    if settings.mode == "on" and gate != "live":
        # In dry_run the unbound gate is only recorded, so measure e runs with no conductor.
        return "conductor_unbound"
    if settings.simulated:
        if _within(row["dry_run_last_wake_at"], now, settings.min_interval_ms):
            return "conductor_spacing"
    elif row["last_real_wake_launch_id"] == launch and _within(
        row["last_real_wake_at"], now, settings.min_interval_ms
    ):
        return "conductor_spacing"
    return None


def _closed(
    connection: sqlite3.Connection,
    slug: str,
    settings: WakeSettings,
    gate: str,
    launch: int | None,
    row: dict[str, Any],
    now: int,
) -> str | None:
    """The first closed gate for a pass. The message path's own gates never close the claim."""
    closed = workplace_gate(settings, gate, launch, row, now)
    if closed is not None or not settings.sends:
        return closed
    path = row["message_path"]
    if path == "failing":
        # A try that was taken back counts as well. One in the future would hide the newer ones.
        (tried,) = connection.execute(
            """SELECT MAX(created_at) FROM backlog_wakes
               WHERE workplace=? AND conductor_launch_id=? AND path='message' AND created_at<=?""",
            (slug, launch, now),
        ).fetchone()
        if any(_within(at, now, PROBE_MS) for at in (tried, row["last_real_wake_at"])):
            return "wake_failing"
    if not _on_its_way(connection, slug, launch):
        return "outstanding_message" if _waits_elsewhere(connection, slug, launch, now) else None
    return "outstanding_message" if path == "ok" else f"wake_{path}"


def _within(last: int | None, now: int, limit_ms: int) -> bool:
    """Whether a wake at ``last`` is less than ``limit_ms`` ago.

    A time later than now (the clock stepped back) counts as elapsed. Otherwise every wake would
    stop for as long as the clock had been ahead, restarts included. Each wake stores the time now,
    so an item gets one early wake from it at most.
    """
    return last is not None and last <= now and now - last < limit_ms


# ------------------------------------------------------------------ the pass (§2.2)

_SKIPS: dict[str, SkipReason] = {
    "conductor_unbound": "conductor_unbound",
    "conductor_spacing": "conductor_spacing",
    "no_wake_ready": "no_wake_ready",
    "outstanding_message": "outstanding_message",
    "wake_failing": "wake_failing",
    "wake_stalled": "wake_stalled",
}


def after_refresh(
    database: Path,
    slug: str,
    settings: WakeSettings,
    *,
    refresh_id: str,
    committed: int | None,
    max_heavy: int,
    server_instance_id: str,
    mirror: bool,
    now: int,
    sending: Collection[str] = (),
) -> "Send | None":
    """The wake pass after a successful refresh, under its lock. It never raises into refresh.

    It returns the message to send once the lock is released, if there is one.
    """
    try:
        return _pass(
            database,
            slug,
            settings,
            refresh_id=refresh_id,
            committed=committed,
            max_heavy=max_heavy,
            server_instance_id=server_instance_id,
            mirror=mirror,
            now=now,
            sending=sending,
        )
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            # Best effort: the refresh holds the workplace lock, so it doesn't wait for the database
            # again just to record the skip. The next pass decides afresh.
            logger.warning("Backlog wake pass skipped (db_busy)")
            return None
        logger.warning("Backlog wake pass skipped (%s)", type(exc).__name__)
        _skip_safely(database, slug, "pass_error", now, mirror)
    except Exception as exc:
        logger.warning("Backlog wake pass failed (%s)", type(exc).__name__)
        _skip_safely(database, slug, "pass_error", now, mirror)
    return None


def _skip_safely(database: Path, slug: str, reason: SkipReason, now: int, mirror: bool) -> None:
    try:
        with connect(database, "write") as connection:
            if _skip(connection, slug, _workplace_row(connection, slug), reason, now, mirror):
                _touch(connection, slug, now)
    except Exception as exc:
        logger.warning("Backlog wake skip not recorded (%s)", type(exc).__name__)


def _skip(
    connection: sqlite3.Connection,
    slug: str,
    row: dict[str, Any],
    reason: SkipReason,
    now: int,
    mirror: bool,
) -> bool:
    """Record a skip only when its reason changed; a wake resets it, so a repeat shows again."""
    if row["last_skip_reason"] == reason:
        return False
    _ensure_workplace(connection, slug)
    connection.execute(
        "UPDATE backlog_wake_workplace SET last_skip_reason=? WHERE workplace=?",
        (reason, slug),
    )
    history.record(connection, slug, now, "wake_skipped", mirror=mirror, skip_reason=reason)
    return True


def _ensure_workplace(connection: sqlite3.Connection, slug: str) -> None:
    connection.execute(
        "INSERT OR IGNORE INTO backlog_wake_workplace (workplace) VALUES (?)", (slug,)
    )


def _touch(connection: sqlite3.Connection, slug: str, now: int) -> None:
    connection.execute(
        """UPDATE backlog_wake_workplace SET last_change_at=?, version=version+1
           WHERE workplace=?""",
        (now, slug),
    )


def _episodes(connection: sqlite3.Connection, slug: str, now: int) -> bool:
    """Close the episodes that are over; open a row for each new ready or returned one."""
    changed = False
    returned = returned_work(connection, slug, now)
    current = set(returned) | {
        (row[0], row[1])
        for row in connection.execute(
            """SELECT item_id, episode_id FROM backlog_projection
               WHERE workplace=? AND episode_id IS NOT NULL""",
            (slug,),
        )
    }
    for item_id, episode_id in connection.execute(
        """SELECT item_id, episode_id FROM backlog_wake_episodes
           WHERE workplace=? AND closed_at IS NULL""",
        (slug,),
    ).fetchall():
        if (item_id, episode_id) not in current:
            connection.execute(
                """UPDATE backlog_wake_episodes SET closed_at=?, version=version+1
                   WHERE workplace=? AND item_id=? AND episode_id=? AND closed_at IS NULL""",
                (now, slug, item_id, episode_id),
            )
            changed = True
    inserted = connection.execute(
        """INSERT OR IGNORE INTO backlog_wake_episodes (workplace,item_id,episode_id,ready_since)
           SELECT workplace, item_id, episode_id, ready_since FROM backlog_projection
           WHERE workplace=? AND state='ready' AND rule='eligible' AND episode_id IS NOT NULL
             AND ready_since IS NOT NULL""",
        (slug,),
    )
    changed = changed or inserted.rowcount > 0
    for item_id, episode_id in returned:
        # The same event can come back. It keeps its count.
        opened = connection.execute(
            """INSERT INTO backlog_wake_episodes (workplace,item_id,episode_id,ready_since)
               VALUES (?,?,?,?) ON CONFLICT (workplace,item_id,episode_id)
               DO UPDATE SET closed_at=NULL, version=version+1 WHERE closed_at IS NOT NULL""",
            (slug, item_id, episode_id, now),
        )
        changed = changed or opened.rowcount > 0
    return changed


def _pass(
    database: Path,
    slug: str,
    settings: WakeSettings,
    *,
    refresh_id: str,
    committed: int | None,
    max_heavy: int,
    server_instance_id: str,
    mirror: bool,
    now: int,
    sending: Collection[str],
) -> "Send | None":
    """W1: one write transaction. Nothing is written when nothing changed (§2.2)."""
    if settings.sends:
        _take_back(database, slug, settings, max_heavy, sending, now)
    with connect(database, "write") as connection:
        if settings.sends:
            _sync(connection, slug, sending, now, mirror)
        row = _workplace_row(connection, slug)
        if store.workplace(connection, slug).input_revision != committed:
            # Something wrote after the refresh this pass follows; its hint brings the next pass.
            if _skip(connection, slug, row, "projection_moved", now, mirror):
                _touch(connection, slug, now)
            return None
        gate, launch = conductor_gate(connection, slug)
        changed = _episodes(connection, slug, now)
        if (gate == "live") == (row["unbound_since"] is not None):
            _ensure_workplace(connection, slug)
            connection.execute(
                "UPDATE backlog_wake_workplace SET unbound_since=? WHERE workplace=?",
                (None if gate == "live" else now, slug),
            )
            changed = True
        found, selection = evaluate(connection, slug, settings, max_heavy, now)
        closed = _closed(connection, slug, settings, gate, launch, row, now)
        outgoing = None
        if settings.sends and closed is None and launch is not None:
            outgoing = _message(
                connection,
                slug,
                _fitting(slug, selection),
                launch=launch,
                refresh_id=refresh_id,
                server_instance_id=server_instance_id,
                mirror=mirror,
                now=now,
            )
        if outgoing is not None:
            changed = True
        elif settings.simulated and closed is None and selection:
            _dry_run(
                connection,
                slug,
                selection,
                gate=gate,
                launch=launch,
                refresh_id=refresh_id,
                server_instance_id=server_instance_id,
                mirror=mirror,
                now=now,
            )
            changed = True
        elif settings.simulated or settings.sends or closed is not None:
            # In `on` without messages an open pass writes no wake row and no skip: it keeps
            # episodes and late current for the claim, which is what delivers.
            reason = _SKIPS.get(closed or "no_wake_ready", "pass_error")
            changed = _skip(connection, slug, row, reason, now, mirror) or changed
        changed = _mark_late(connection, slug, found, settings, now, mirror) or changed
        if changed:
            _ensure_workplace(connection, slug)
            _touch(connection, slug, now)
        return outgoing


def _late_reason(candidate: Candidate, settings: WakeSettings, now: int) -> LateReason | None:
    """Why a ready item is late now, from the gates as this pass read them (§5.1).

    A last wake later than now is elapsed, as for spacing. A ready time later than now is age zero:
    the mark lasts for the episode, so a clock that steps back must not mark a fresh item.
    """
    if candidate.returned is not None or candidate.ready_since is None:
        return None
    if candidate.decision in ("not_ready", "attempt_live", "not_ours"):
        return None
    if (
        candidate.ready_before_counts
        and candidate.count >= settings.max_per_episode
        and not _within(candidate.last, now, settings.spacing_ms)
    ):
        return "woken_not_started"
    if now - candidate.ready_since >= settings.late_ready_ms:
        return "ready_too_long"
    return None


def _mark_late(
    connection: sqlite3.Connection,
    slug: str,
    found: list[Candidate],
    settings: WakeSettings,
    now: int,
    mirror: bool,
) -> bool:
    """Store late in the mode's own columns, with one event per episode, reason and mode.

    A mark lasts until its episode ends and keeps its first time. Only `ready_too_long` changes, to
    `woken_not_started`. The item's projection never moves.
    """
    prefix = "dry_run_" if settings.simulated else ""
    changed = False
    for candidate in found:
        reason = _late_reason(candidate, settings, now)
        if reason is None or candidate.late in (reason, "woken_not_started"):
            continue
        connection.execute(
            f"""UPDATE backlog_wake_episodes SET {prefix}late_reason=?,
                {prefix}late_at=COALESCE({prefix}late_at, ?), version=version+1
                WHERE workplace=? AND item_id=? AND episode_id=?""",
            (reason, now, slug, candidate.item_id, candidate.episode_id),
        )
        history.record(
            connection,
            slug,
            now,
            "late",
            mirror=mirror,
            item_id=candidate.item_id,
            late_reason=reason,
            episode_id=candidate.episode_id,
            ready_since=candidate.ready_since,
            simulated=settings.simulated,
        )
        changed = True
    return changed


def _dry_run(
    connection: sqlite3.Connection,
    slug: str,
    selection: list[Candidate],
    *,
    gate: str,
    launch: int | None,
    refresh_id: str,
    server_instance_id: str,
    mirror: bool,
    now: int,
) -> None:
    """One final `dry_run` ledger row; only the dry-run columns move (P1-3)."""
    _record_wake(
        connection,
        slug,
        selection,
        path="dry_run",
        status="dry_run",
        gate=gate,
        launch=launch,
        refresh_id=refresh_id,
        key=None,
        server_instance_id=server_instance_id,
        mirror=mirror,
        now=now,
    )
    _ensure_workplace(connection, slug)
    connection.execute(
        """UPDATE backlog_wake_workplace SET dry_run_last_wake_at=?, last_skip_reason=NULL
           WHERE workplace=?""",
        (now, slug),
    )


def _record_wake(
    connection: sqlite3.Connection,
    slug: str,
    selection: list[Candidate],
    *,
    path: Literal["dry_run", "stop_hook", "message"],
    status: str,
    gate: str,
    launch: int | None,
    refresh_id: str | None,
    key: str | None,
    server_instance_id: str,
    mirror: bool,
    now: int,
    terminal_id: str | None = None,
) -> str:
    """One ledger row with its items, counts and events. Dry-run counts in its own columns.

    Every row but a message's is final. ``terminal_id`` is a message's address.
    """
    wake_id = uuid4().hex
    simulated = path == "dry_run"
    connection.execute(
        """INSERT INTO backlog_wakes
           (workplace,wake_id,path,status,conductor_launch_id,conductor_gate,refresh_id,
            idempotency_key,created_at,server_instance_id,conductor_terminal_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            slug,
            wake_id,
            path,
            status,
            launch,
            gate,
            refresh_id,
            key,
            now,
            server_instance_id,
            terminal_id,
        ),
    )
    counted = (
        "dry_run_count=dry_run_count+1, dry_run_last_at=?"
        if simulated
        else f"wake_count=wake_count+1, last_path='{path}', last_wake_at=?"
    )
    items: list[dict[str, Any]] = []
    for position, candidate in enumerate(selection, start=1):
        connection.execute(
            """INSERT INTO backlog_wake_items
               (workplace,wake_id,item_id,episode_id,position,weight,prior_last_wake_at)
               VALUES (?,?,?,?,?,?,?)""",
            (
                slug,
                wake_id,
                candidate.item_id,
                candidate.episode_id,
                position,
                candidate.weight,
                candidate.last,
            ),
        )
        connection.execute(
            f"""UPDATE backlog_wake_episodes SET {counted}, version=version+1
                WHERE workplace=? AND item_id=? AND episode_id=?""",
            (now, slug, candidate.item_id, candidate.episode_id),
        )
        items.append(
            dict(
                item_id=candidate.item_id,
                wake_id=wake_id,
                episode_id=candidate.episode_id,
                wake_count=candidate.count + 1,
                path=path,
                simulated=simulated,
            )
        )
    history.record(
        connection,
        slug,
        now,
        "wake_sent",
        mirror=mirror,
        wake_id=wake_id,
        path=path,
        item_count=len(selection),
        simulated=simulated,
        conductor_launch_id=launch,
    )
    for item in items:
        history.record(connection, slug, now, "wake_item", mirror=mirror, **item)
    return wake_id


# ------------------------------------------------------------------ the text (§3.1)

MAX_LINE = 600
MAX_TITLE = 60
_STALE_NOTE = (
    "This list may be out of date by the time you read it; "
    "check backlog_list or `cao backlog list --state ready --workplace {slug}`."
)
_RETURNED_NOTE = (
    "What came back needs a decision or work on its pull request. "
    "backlog_start can't start it while it waits."
)


def _entry(key: str, detail: str, title: str) -> str:
    """One item of the text, with its weight or why it came back.

    A title is quoted data on one line: no control or format character.
    """
    clean = "".join(char if char.isprintable() else " " for char in title)[:MAX_TITLE]
    return f"{key} ({detail}) {json.dumps(clean, ensure_ascii=False)}"


def _line(
    slug: str, wake_id: str, entries: list[str], at: int, returned: Collection[str] = ()
) -> str:
    stamp = datetime.fromtimestamp(at / 1000, timezone.utc).strftime("%H:%MZ")
    parts = [("ready", entries), ("came back", returned)]
    text = "; ".join(f"{name}: {'; '.join(items)}" for name, items in parts if items)
    return f"{text} [backlog {slug} wake {wake_id[:12]}, as of {stamp}]"


def _fitting(slug: str, selection: list[Candidate]) -> list[Candidate]:
    """The first items whose text fits the line. The rest are neither shown nor counted."""
    shown = list(selection)
    while shown:
        ready = [_entry(c.key, c.weight, c.title) for c in shown if c.returned is None]
        returned = [_entry(c.key, c.returned, c.title) for c in shown if c.returned is not None]
        if len(_line(slug, "0" * 12, ready, 0, returned)) <= MAX_LINE:
            break
        shown.pop()
    return shown


# ------------------------------------------------------------------ the claim (§4.3)


def claimant(connection: sqlite3.Connection, slug: str, caller_id: str) -> int | None:
    """The bound, live launch when ``caller_id`` is its terminal, else None. It writes nothing.

    Advisory, as for `start`, until agents have their own identity (#1674).
    """
    _, launch = conductor_gate(connection, slug)
    row = conductor.binding_row(connection, slug)
    return launch if row is not None and row["terminal_id"] == caller_id else None


def replay(connection: sqlite3.Connection, slug: str, key: str) -> dict[str, Any] | None:
    """The answer already given for ``key``, or None. It writes nothing."""
    row = connection.execute(
        "SELECT wake_id FROM backlog_wakes WHERE workplace=? AND idempotency_key=?", (slug, key)
    ).fetchone()
    return _answer(connection, slug, row["wake_id"]) if row is not None else None


# A wake that failed for one launch says nothing to the next one, so it doesn't count there.
_COUNTED = """v.path!='dry_run' AND v.status!='withdrawn'
    AND NOT (v.status IN ('failed','orphaned','lost') AND v.conductor_launch_id!={launch})"""


def _answer(connection: sqlite3.Connection, slug: str, wake_id: str) -> dict[str, Any]:
    """What a claim hands over, built from its stored rows, so a replay says the same.

    An item's count is its episode's real wakes up to this one.
    """
    rows = connection.execute(
        f"""SELECT t.item_id, i.item_key, t.weight, i.title, t.episode_id, w.created_at,
                  (SELECT COUNT(*) FROM backlog_wake_items o JOIN backlog_wakes v
                     ON v.workplace=o.workplace AND v.wake_id=o.wake_id
                   WHERE o.workplace=t.workplace AND o.episode_id=t.episode_id
                     AND v.rowid<=w.rowid
                     AND {_COUNTED.format(launch='w.conductor_launch_id')}) AS wake_count
           FROM backlog_wakes w
           JOIN backlog_wake_items t ON t.workplace=w.workplace AND t.wake_id=w.wake_id
           JOIN backlog_items i ON i.workplace=t.workplace AND i.item_id=t.item_id
           WHERE w.workplace=? AND w.wake_id=? ORDER BY t.position""",
        (slug, wake_id),
    ).fetchall()
    at = rows[0]["created_at"]
    causes = (
        returned_work(connection, slug, at)
        if any(_is_returned(row["episode_id"]) for row in rows)
        else {}
    )
    items, ready, returned = [], [], []
    for row in rows:
        item = {name: row[name] for name in ("weight", "title", "episode_id", "wake_count")}
        item = {"key": row["item_key"]} | item
        if _is_returned(row["episode_id"]):
            # A replay can come after the next reading, which may no longer show the event.
            why = causes.get((row["item_id"], row["episode_id"]), "its pull request")
            item["returned"] = why
            returned.append(_entry(row["item_key"], why, row["title"]))
        else:
            ready.append(_entry(row["item_key"], row["weight"], row["title"]))
        items.append(item)
    notes = [_STALE_NOTE] if ready else []
    notes += [_RETURNED_NOTE] if returned else []
    lines = [_line(slug, wake_id, ready, at, returned), *(note.format(slug=slug) for note in notes)]
    return {"wake_id": wake_id, "items": items, "text": "\n".join(lines)}


def _unseen(connection: sqlite3.Connection, slug: str, launch: int) -> frozenset[tuple[str, int]]:
    """The items of a message this launch hasn't been given yet, each with that wake's time.

    Spacing counts from what the conductor saw. Taking the message back undoes its wake's time.
    """
    return frozenset(
        (row["item_id"], row["created_at"])
        for row in connection.execute(
            """SELECT i.item_id, w.created_at FROM backlog_wakes w JOIN backlog_wake_items i
                 ON i.workplace=w.workplace AND i.wake_id=w.wake_id
               WHERE w.workplace=? AND w.conductor_launch_id=? AND w.path='message'
                 AND w.status IN ('enqueuing','queued')""",
            (slug, launch),
        )
    )


def claim(
    database: Path,
    slug: str,
    settings: WakeSettings,
    *,
    caller_id: str,
    key: str,
    max_heavy: int,
    server_instance_id: str,
    mirror: bool,
    clock: Callable[[], int],
    sending: Collection[str] = (),
) -> tuple[str, dict[str, Any]]:
    """Pick and record the conductor's work in one write transaction, under the workplace lock.

    Everything is read again here, the time included: a time read before the locks could be earlier
    than another claim's wake, and a wake later than now counts as elapsed.
    """
    nothing: dict[str, Any] = {"items": []}
    with connect(database, "write", timeout=CLAIM_WAIT_SECONDS) as connection:
        now = clock()
        launch = claimant(connection, slug, caller_id)
        if launch is None:
            return "empty", nothing
        stored = replay(connection, slug, key)
        if stored is not None:
            return "replay", stored
        if settings.sends:
            _sync(connection, slug, sending, now, mirror)
            if _on_its_way(connection, slug, launch):
                # Being stored or typed: the conductor is getting that one.
                return "empty", nothing
        row = _workplace_row(connection, slug)
        if workplace_gate(settings, "live", launch, row, now) is not None:
            return "empty", nothing
        _, selection = evaluate(connection, slug, settings, max_heavy, now)
        selection = _fitting(slug, selection)
        if not selection:
            return "empty", nothing
        # The item may have become ready in a refresh that no pass has followed yet.
        _episodes(connection, slug, now)
        wake_id = _record_wake(
            connection,
            slug,
            selection,
            path="stop_hook",
            status="claimed",
            gate="live",
            launch=launch,
            refresh_id=None,
            key=key,
            server_instance_id=server_instance_id,
            mirror=mirror,
            now=now,
        )
        _ensure_workplace(connection, slug)
        connection.execute(
            """UPDATE backlog_wake_workplace SET last_real_wake_at=?, last_real_wake_launch_id=?,
               last_skip_reason=NULL, consecutive_failures=0,
               message_path=CASE message_path WHEN 'failing' THEN 'ok' ELSE message_path END
               WHERE workplace=?""",
            (now, launch, slug),
        )
        _touch(connection, slug, now)
        return "items", _answer(connection, slug, wake_id)


# ------------------------------------------------------------------ the message (§3)


@dataclass(frozen=True)
class Send:
    """A message whose wake is recorded and which isn't stored yet."""

    wake_id: str
    launch: int
    terminal_id: str
    text: str


def _on_its_way(connection: sqlite3.Connection, slug: str, launch: int | None) -> bool:
    """Whether this launch has a message whose outcome isn't known yet."""
    row = connection.execute(
        """SELECT 1 FROM backlog_wakes WHERE workplace=? AND conductor_launch_id=?
           AND path='message' AND status IN ('enqueuing','queued')""",
        (slug, launch),
    ).fetchone()
    return row is not None


def _waits_elsewhere(
    connection: sqlite3.Connection, slug: str, launch: int | None, now: int
) -> bool:
    """Whether a message of another workplace with this conductor waits, or is being stored.

    The inbox row decides, not the ledger: only that workplace's own refresh records an outcome,
    and it may never have one again. Only sending asks this. The hook hands over other items.
    """
    others = connection.execute(
        """SELECT DISTINCT workplace FROM backlog_wakes
           WHERE workplace!=? AND status IN ('enqueuing','queued')""",
        (slug,),
    ).fetchall()
    return any(
        row["conductor_launch_id"] == launch
        and (row["message_status"] == "pending" or abs(now - row["created_at"]) < PASTE_SETTLE_MS)
        for (other,) in others
        for row in _outstanding(connection, other)
    )


# Whether an inbox row holds the message of the wake ``w``.
_ITS_MESSAGE = """{inbox}.receiver_id=w.conductor_terminal_id
    AND {inbox}.sender_id=w.conductor_terminal_id AND {inbox}.is_system_notice=1
    AND instr({inbox}.message, '[backlog ' || w.workplace || ' wake '
                               || substr(w.wake_id, 1, 12) || ',') > 0"""


def _outstanding(connection: sqlite3.Connection, slug: str) -> list[sqlite3.Row]:
    """Every message wake with no outcome, each with its inbox row.

    The row is read by its id. Only a wake that isn't linked yet needs a search through the inbox
    for the text's token. The token is checked even when the id is known: SQLite may give a deleted
    row's id again.
    """
    found: list[sqlite3.Row] = connection.execute(
        f"""SELECT w.*, m.id AS message_id, m.status AS message_status, m.last_error AS note,
                  EXISTS (SELECT 1 FROM terminals t WHERE t.id=w.conductor_terminal_id) AS receiver
           FROM backlog_wakes w LEFT JOIN inbox m
             ON m.id=COALESCE(w.inbox_id, (SELECT MIN(s.id) FROM inbox s
                                           WHERE {_ITS_MESSAGE.format(inbox="s")}))
            AND {_ITS_MESSAGE.format(inbox="m")}
           WHERE w.workplace=? AND w.path='message' AND w.status IN ('enqueuing','queued')
           ORDER BY w.rowid""",
        (slug,),
    ).fetchall()
    return found


def _waiting(
    connection: sqlite3.Connection, slug: str, sending: Collection[str]
) -> list[sqlite3.Row]:
    """The messages that can still be taken back. One this server is storing now isn't."""
    return [
        row
        for row in _outstanding(connection, slug)
        if row["message_status"] == "pending" and row["wake_id"] not in sending
    ]


def _withdraw(message_id: int, note: str) -> bool:
    # The database module imports much of the server, so it is loaded only when it's needed.
    from cli_agent_orchestrator.clients import database as inbox

    return inbox.withdraw_pending_message(message_id, note)


def _take_back(
    database: Path,
    slug: str,
    settings: WakeSettings,
    max_heavy: int,
    sending: Collection[str],
    now: int,
) -> None:
    """R0 and C0: withdraw a waiting message that is out of date. ``_sync`` records it.

    A failure only means that the message stays, so it is logged and the pass goes on.
    """
    try:
        with connect(database, "read") as connection:
            waiting = _waiting(connection, slug, sending)
            if not waiting:
                return
            _, launch = conductor_gate(connection, slug)
            stays = _workplace_row(connection, slug)["message_path"] != "ok"
            found, _ = evaluate(connection, slug, settings, max_heavy, now)
            # An item handed over since then has a later wake, so its message isn't needed for it.
            ready = {(c.item_id, c.episode_id, c.last) for c in found if c.ready_before_counts}
            due = []
            for row in waiting:
                current = {
                    item["episode_id"]: (item["item_id"], item["episode_id"], row["created_at"])
                    in ready
                    for item in _wake_items(connection, slug, row["wake_id"])
                }
                # A ready item that was started since is harmless in the text. A failed check that
                # was answered since would send the conductor after nothing.
                over = any(_is_returned(key) and not stands for key, stands in current.items())
                if row["conductor_launch_id"] != launch or over or not any(current.values()):
                    due.append((row["message_id"], WITHDRAWN))
                elif not stays and not _within(row["created_at"], now, settings.spacing_ms):
                    due.append((row["message_id"], WITHDRAWN_STALE))
        for message_id, note in due:
            _withdraw(message_id, note)
    except Exception as exc:
        logger.warning("Backlog wake message not taken back (%s)", type(exc).__name__)


def _wake_items(connection: sqlite3.Connection, slug: str, wake_id: str) -> list[sqlite3.Row]:
    query = "SELECT * FROM backlog_wake_items WHERE workplace=? AND wake_id=?"
    return connection.execute(query, (slug, wake_id)).fetchall()


def _sync(
    connection: sqlite3.Connection, slug: str, sending: Collection[str], now: int, mirror: bool
) -> None:
    """Record what became of each message, from its inbox row (§3.3, §3.4).

    A row this server is storing now is left alone. Any other `enqueuing` row is from a crash or a
    failed store: the message is found and followed, or it is `lost` and never stored again.
    """
    _, launch = conductor_gate(connection, slug)
    changed = False
    for row in _outstanding(connection, slug):
        if row["wake_id"] in sending:
            continue
        state, seen = row["message_status"], row["delivered_seen_at"]
        if row["status"] == "enqueuing" and state is not None:
            _queued(connection, slug, row["wake_id"], row["message_id"], now, mirror)
            changed = True
        outcome = None
        if state is None:
            outcome = "lost"
        elif state == "failed":
            outcome = "failed" if row["receiver"] else "orphaned"
            if row["note"] in (WITHDRAWN, WITHDRAWN_STALE):
                outcome = "withdrawn"
        elif state == "delivered" and seen is not None:
            if _within(seen, now, PASTE_SETTLE_MS):
                continue
            outcome = "pasted"
        if outcome is not None:
            _finish(connection, slug, row, outcome, launch, now, mirror)
        elif state == "pending" and seen is None:
            continue
        else:
            connection.execute(
                """UPDATE backlog_wakes SET delivered_seen_at=?, version=version+1
                   WHERE workplace=? AND wake_id=?""",
                (now if state == "delivered" else None, slug, row["wake_id"]),
            )
        changed = True
    if _follow_launch(connection, slug, launch) or changed:
        _touch(connection, slug, now)


def _follow_launch(connection: sqlite3.Connection, slug: str, launch: int | None) -> bool:
    """A new launch starts with a clean message path, and with the wakes the last one never got."""
    if launch is None:
        return False
    path = connection.execute(
        """UPDATE backlog_wake_workplace
           SET message_path='ok', consecutive_failures=0, stale_withdrawals=0
           WHERE workplace=? AND (message_path!='ok' OR consecutive_failures OR stale_withdrawals)
             AND ?!=(SELECT conductor_launch_id FROM backlog_wakes
                     WHERE workplace=? AND path='message' ORDER BY rowid DESC LIMIT 1)""",
        (slug, launch, slug),
    )
    counted = f"""(SELECT COUNT(*) FROM backlog_wake_items i JOIN backlog_wakes v
                    ON v.workplace=i.workplace AND v.wake_id=i.wake_id
                  WHERE i.workplace=backlog_wake_episodes.workplace
                    AND i.item_id=backlog_wake_episodes.item_id
                    AND i.episode_id=backlog_wake_episodes.episode_id
                    AND {_COUNTED.format(launch="?")})"""
    given_back = connection.execute(
        f"""UPDATE backlog_wake_episodes SET wake_count={counted}, version=version+1
            WHERE workplace=? AND closed_at IS NULL AND (item_id, episode_id) IN
              (SELECT o.item_id, o.episode_id FROM backlog_wakes w JOIN backlog_wake_items o
                 ON o.workplace=w.workplace AND o.wake_id=w.wake_id
               WHERE w.workplace=? AND w.status IN ('failed','orphaned','lost')
                 AND w.conductor_launch_id!=?)
              AND wake_count>{counted}""",
        (launch, slug, slug, launch, launch),
    )
    return path.rowcount + given_back.rowcount > 0


def _finish(
    connection: sqlite3.Connection,
    slug: str,
    row: sqlite3.Row,
    outcome: str,
    launch: int | None,
    now: int,
    mirror: bool,
) -> None:
    """The final outcome of a message, with what it changes in the counts, limits and path."""
    wake_id = row["wake_id"]
    connection.execute(
        """UPDATE backlog_wakes SET status=?, outcome_at=?, version=version+1
           WHERE workplace=? AND wake_id=?""",
        (outcome, now, slug, wake_id),
    )
    history.record(
        connection, slug, now, "wake_delivered", mirror=mirror, wake_id=wake_id, delivery=outcome
    )
    # Only the bound launch's messages say anything about its path and its interval.
    mine = row["conductor_launch_id"] == launch
    if outcome == "withdrawn":
        _give_back(connection, slug, row)
        if mine and row["note"] == WITHDRAWN_STALE:
            _count_stale(connection, slug, now, mirror)
        return
    if outcome == "orphaned" or (outcome == "lost" and row["inbox_id"] is None):
        # Nobody was shown it, and it says nothing about the inbox. A lost one keeps its count: with
        # no inbox row nothing proves that, and the limit is what ends a store that always fails.
        return
    # The limits count from when it was typed. A failed one may have been typed as well.
    pasted = outcome == "pasted"
    seen = min(row["delivered_seen_at"], now) if pasted else now
    connection.execute(
        """UPDATE backlog_wake_episodes SET last_wake_at=?, version=version+1
           WHERE workplace=? AND last_wake_at=? AND (item_id, episode_id) IN
             (SELECT item_id, episode_id FROM backlog_wake_items WHERE workplace=? AND wake_id=?)""",
        (seen, slug, row["created_at"], slug, wake_id),
    )
    if mine:
        path = (
            "message_path='ok', consecutive_failures=0, stale_withdrawals=0"
            if pasted
            else f"""consecutive_failures=consecutive_failures+1, message_path=CASE
                 WHEN consecutive_failures+1>={MAX_FAILURES} THEN 'failing' ELSE message_path END"""
        )
        connection.execute(
            f"""UPDATE backlog_wake_workplace SET last_real_wake_at=?, last_real_wake_launch_id=?,
                {path} WHERE workplace=?""",
            (seen, launch, slug),
        )


def _count_stale(connection: sqlite3.Connection, slug: str, now: int, mirror: bool) -> None:
    """Messages taken back unseen since one was typed or this launch was bound, up to `stalled`:
    then the next one stays."""
    row = _workplace_row(connection, slug)
    count, path = row["stale_withdrawals"] + 1, row["message_path"]
    if path == "ok" and count >= MAX_STALE_WITHDRAWALS:
        path, reason = "stalled", "wake_stalled"
        history.record(connection, slug, now, "wake_skipped", mirror=mirror, skip_reason=reason)
    changes = (
        "UPDATE backlog_wake_workplace SET stale_withdrawals=?, message_path=? WHERE workplace=?"
    )
    connection.execute(changes, (count, path, slug))


def _give_back(connection: sqlite3.Connection, slug: str, row: sqlite3.Row) -> None:
    """Undo a withdrawn message's count and time: the inbox proved that nobody saw it."""
    for item in _wake_items(connection, slug, row["wake_id"]):
        episode = (slug, item["item_id"], item["episode_id"])
        connection.execute(
            """UPDATE backlog_wake_episodes SET wake_count=MAX(wake_count-1, 0),
               last_wake_at=CASE WHEN last_wake_at=? THEN ? ELSE last_wake_at END,
               last_path=(SELECT w.path FROM backlog_wake_items i JOIN backlog_wakes w
                            ON w.workplace=i.workplace AND w.wake_id=i.wake_id
                          WHERE i.workplace=? AND i.item_id=? AND i.episode_id=?
                            AND w.path!='dry_run' AND w.status!='withdrawn'
                          ORDER BY w.rowid DESC LIMIT 1), version=version+1
               WHERE workplace=? AND item_id=? AND episode_id=?""",
            (row["created_at"], item["prior_last_wake_at"], *episode, *episode),
        )


def _message(
    connection: sqlite3.Connection,
    slug: str,
    selection: list[Candidate],
    *,
    launch: int,
    refresh_id: str,
    server_instance_id: str,
    mirror: bool,
    now: int,
) -> Send | None:
    """Record one message wake as `enqueuing`. The caller sends it after the commit."""
    row = conductor.binding_row(connection, slug)
    if row is None or not selection:
        return None
    wake_id = _record_wake(
        connection,
        slug,
        selection,
        path="message",
        status="enqueuing",
        gate="live",
        launch=launch,
        refresh_id=refresh_id,
        key=None,
        server_instance_id=server_instance_id,
        mirror=mirror,
        now=now,
        terminal_id=row["terminal_id"],
    )
    _ensure_workplace(connection, slug)
    connection.execute(
        "UPDATE backlog_wake_workplace SET last_skip_reason=NULL WHERE workplace=?", (slug,)
    )
    return Send(wake_id, launch, row["terminal_id"], _answer(connection, slug, wake_id)["text"])


def _queued(
    connection: sqlite3.Connection,
    slug: str,
    wake_id: str,
    inbox_id: int,
    now: int,
    mirror: bool,
) -> bool:
    """W2: the message is stored. False when its wake has ended, so nobody would follow it."""
    stored = connection.execute(
        """UPDATE backlog_wakes SET status='queued', inbox_id=?, version=version+1
           WHERE workplace=? AND wake_id=? AND status='enqueuing'""",
        (inbox_id, slug, wake_id),
    )
    if stored.rowcount == 1:
        history.record(
            connection, slug, now, "wake_queued", mirror=mirror, wake_id=wake_id, inbox_id=inbox_id
        )
    # A pass that found the message first has written this already.
    known = connection.execute(
        "SELECT 1 FROM backlog_wakes WHERE workplace=? AND wake_id=? AND inbox_id=?",
        (slug, wake_id, inbox_id),
    )
    return known.fetchone() is not None


def send(
    database: Path, slug: str, outgoing: Send, *, mirror: bool, clock: Callable[[], int]
) -> None:
    """Store the message and ask for its delivery, with no lock and no transaction. Never raises.

    The conductor is both ends: it is the one address CAO knows, and the system notice flag keeps
    it from counting as anyone's answer. A fault leaves the row for ``_sync``, which never stores
    a second message.
    """
    from cli_agent_orchestrator.clients import database as inbox
    from cli_agent_orchestrator.services.inbox_service import inbox_service

    address = outgoing.terminal_id
    try:
        with connect(database, "read") as connection:
            live = conductor_gate(connection, slug)[1] == outgoing.launch
        message, outcome = None, "withdrawn"
        if live:
            try:
                message = inbox.create_inbox_message(
                    address, address, outgoing.text, is_system_notice=True
                )
            except ValueError:
                outcome = "orphaned"
        if message is None:
            with connect(database, "write") as connection:
                for row in _outstanding(connection, slug):
                    if row["wake_id"] == outgoing.wake_id:
                        _finish(connection, slug, row, outcome, outgoing.launch, clock(), mirror)
                _touch(connection, slug, clock())
            return
        try:
            with connect(database, "write") as connection:
                followed = _queued(connection, slug, outgoing.wake_id, message.id, clock(), mirror)
            if not followed:
                # Another server, starting while this one stops, has called the wake lost.
                _withdraw(message.id, WITHDRAWN)
        finally:
            inbox_service.deliver_pending_in_background(address)
    except Exception as exc:
        logger.warning("Backlog wake message not sent (%s)", type(exc).__name__)


def make_way(
    database: Path,
    slug: str,
    settings: WakeSettings,
    *,
    caller_id: str,
    max_heavy: int,
    sending: Collection[str],
    now: int,
) -> bool:
    """Take the waiting message back before a claim that would hand something over.

    First, so that no item can reach the conductor both ways: if the inbox is already typing it,
    the withdrawal fails and the claim finds the message on its way. False when that took so long
    that the hook has given up; the next pass then sends again.
    """
    started = time.monotonic()
    with connect(database, "read", timeout=CLAIM_WAIT_SECONDS) as connection:
        launch = claimant(connection, slug, caller_id)
        waiting = [
            row["message_id"]
            for row in _waiting(connection, slug, sending)
            if row["conductor_launch_id"] == launch
        ]
        if launch is None or not waiting:
            return True
        unseen = _unseen(connection, slug, launch)
        if not evaluate(connection, slug, settings, max_heavy, now, unseen)[1]:
            return True
    for message_id in waiting:
        _withdraw(message_id, WITHDRAWN)
    return time.monotonic() - started < 2 * CLAIM_WAIT_SECONDS


def withdraw(
    database: Path, slug: str, sending: Collection[str], now: int, mirror: bool
) -> dict[str, Any]:
    """The operator takes the waiting message back, whatever its launch."""
    with connect(database, "read") as connection:
        store.workplace(connection, slug)
        waiting = _waiting(connection, slug, sending)
    taken = [row["wake_id"] for row in waiting if _withdraw(row["message_id"], WITHDRAWN)]
    with connect(database, "write") as connection:
        _sync(connection, slug, sending, now, mirror)
    return {"withdrawn": bool(taken), "wake_id": taken[-1] if taken else None}


def paused(
    connection: sqlite3.Connection, slug: str, settings: WakeSettings
) -> tuple[str, int] | None:
    """Why messages to the bound conductor don't arrive, and since when, for needs-you (§5.2)."""
    gate, launch = conductor_gate(connection, slug)
    row = _workplace_row(connection, slug)
    if not settings.sends or gate != "live" or row["message_path"] == "ok":
        return None
    if row["message_path"] == "failing":
        # The first failure after the last wake that arrived.
        (since,) = connection.execute(
            """SELECT MIN(outcome_at) FROM backlog_wakes
               WHERE workplace=? AND path='message' AND conductor_launch_id=? AND inbox_id NOT NULL
                 AND status IN ('failed','lost') AND rowid>COALESCE(
                   (SELECT MAX(rowid) FROM backlog_wakes
                    WHERE workplace=? AND status IN ('pasted','claimed')), 0)""",
            (slug, launch, slug),
        ).fetchone()
    else:
        (since,) = connection.execute(
            """SELECT MIN(created_at) FROM backlog_history
               WHERE workplace=? AND kind='backlog.wake_skipped'
                 AND json_extract(payload, '$.skip_reason')='wake_stalled'
                 AND created_at>=(SELECT MIN(created_at) FROM backlog_wakes
                   WHERE workplace=? AND path='message' AND conductor_launch_id=?
                     AND rowid>COALESCE((SELECT MAX(rowid) FROM backlog_wakes
                       WHERE workplace=? AND path='message' AND status='pasted'), 0))""",
            (slug, slug, launch, slug),
        ).fetchone()
    return f"wake_{row['message_path']}", since if since is not None else row["last_change_at"]


# ------------------------------------------------------------------ reads (§2.4, §5.3, §6.1)


def _render(candidate: Candidate) -> dict[str, Any]:
    return {
        "item_id": candidate.item_id,
        "key": candidate.key,
        "weight": candidate.weight,
        "priority": candidate.priority,
        "ready_since": candidate.ready_since,
        "episode_id": candidate.episode_id,
        "wake_count": candidate.count,
        "ready_before_counts": candidate.ready_before_counts,
        "decision": candidate.decision,
    } | ({"returned": candidate.returned} if candidate.returned is not None else {})


def preview(
    connection: sqlite3.Connection,
    slug: str,
    settings: WakeSettings,
    max_heavy: int,
    now: int,
) -> dict[str, Any]:
    """What a pass, or in `on` without messages a claim, would pick now from the last projection.

    It runs in the caller's read transaction and writes nothing in any mode.
    """
    store.workplace(connection, slug)
    gate, launch = conductor_gate(connection, slug)
    found, selection = evaluate(connection, slug, settings, max_heavy, now)
    if not settings.simulated:
        selection = _fitting(slug, selection)
    row = _workplace_row(connection, slug)
    closed = _closed(connection, slug, settings, gate, launch, row, now)
    return {
        "mode": settings.mode,
        "as_of": now,
        "conductor_gate": gate,
        "workplace_gate": closed,
        "would_send": [] if closed else [candidate.item_id for candidate in selection],
        "items": [_render(candidate) for candidate in found],
    }


def ledger(
    connection: sqlite3.Connection, slug: str, after: int | None, limit: int
) -> dict[str, Any]:
    """Ledger rows newest first, with their items. Rows a newer binary wrote are left out."""
    store.workplace(connection, slug)
    marks = ",".join("?" for _ in STATUSES)
    paths = ",".join("?" for _ in PATHS)
    clause, params = ("", ()) if after is None else (" AND created_at<?", (after,))
    rows = connection.execute(
        f"""SELECT wake_id, path, status, conductor_gate, conductor_launch_id, refresh_id,
                   created_at, outcome_at FROM backlog_wakes
            WHERE workplace=? AND status IN ({marks}) AND path IN ({paths}){clause}
            ORDER BY created_at DESC, wake_id DESC LIMIT ?""",
        (slug, *STATUSES, *PATHS, *params, limit + 1),
    ).fetchall()
    wakes = []
    for row in rows[:limit]:
        items = connection.execute(
            """SELECT w.item_id, i.item_key AS key, w.episode_id, w.position, w.weight
               FROM backlog_wake_items w JOIN backlog_items i
                 ON i.workplace=w.workplace AND i.item_id=w.item_id
               WHERE w.workplace=? AND w.wake_id=? ORDER BY w.position""",
            (slug, row["wake_id"]),
        ).fetchall()
        wakes.append(dict(row) | {"items": [dict(item) for item in items]})
    return {
        "wakes": wakes,
        "next_cursor": rows[limit - 1]["created_at"] if len(rows) > limit else None,
    }


def workplace_status(
    connection: sqlite3.Connection, slug: str, settings: WakeSettings, now: int
) -> dict[str, Any]:
    gate, launch = conductor_gate(connection, slug)
    row = _workplace_row(connection, slug)
    outstanding = connection.execute(
        """SELECT wake_id FROM backlog_wakes WHERE workplace=? AND path='message'
           AND status IN ('enqueuing','queued') ORDER BY created_at DESC LIMIT 1""",
        (slug,),
    ).fetchone()
    return {
        "mode": settings.mode,
        "conductor_gate": gate,
        "workplace_gate": _closed(connection, slug, settings, gate, launch, row, now),
        "message_path": row["message_path"] if settings.sends else "off",
        "last_change_at": row["last_change_at"],
        "last_skip_reason": row["last_skip_reason"],
        "outstanding": outstanding[0] if outstanding is not None else None,
    }


def item_wake(
    connection: sqlite3.Connection,
    slug: str,
    item_id: str,
    episode_id: str | None,
    settings: WakeSettings,
) -> dict[str, Any]:
    """`show`'s `wake` field for the item's current episode, in the current mode's columns.

    For an item that came back it's the open one of an event, woken last.
    """
    row = None
    woken = "dry_run_last_at" if settings.simulated else "last_wake_at"
    for (opened,) in connection.execute(
        f"""SELECT episode_id FROM backlog_wake_episodes
            WHERE workplace=? AND item_id=? AND closed_at IS NULL ORDER BY {woken} DESC""",
        (slug, item_id),
    ):
        if _is_returned(opened):
            episode_id = opened
            break
    if episode_id is not None:
        row = connection.execute(
            """SELECT * FROM backlog_wake_episodes
               WHERE workplace=? AND item_id=? AND episode_id=?""",
            (slug, item_id, episode_id),
        ).fetchone()
    paths = ("dry_run",) if settings.simulated else ("message", "stop_hook")
    outcome = connection.execute(
        f"""SELECT w.status FROM backlog_wake_items i JOIN backlog_wakes w
              ON w.workplace=i.workplace AND w.wake_id=i.wake_id
            WHERE i.workplace=? AND i.item_id=? AND i.episode_id=?
              AND w.path IN ({",".join("?" for _ in paths)})
            ORDER BY w.created_at DESC LIMIT 1""",
        (slug, item_id, episode_id, *paths),
    ).fetchone()
    if settings.simulated:
        count, last = (row["dry_run_count"], row["dry_run_last_at"]) if row else (0, None)
        path = "dry_run" if last is not None else None
    else:
        count, last = (row["wake_count"], row["last_wake_at"]) if row else (0, None)
        path = row["last_path"] if row else None
    body: dict[str, Any] = {
        "episode_id": episode_id,
        "wake_count": count,
        "last_wake_at": last,
        "last_path": path,
        "last_outcome": outcome[0] if outcome is not None else None,
    }
    if settings.simulated:
        body["simulated"] = True
    return body


def late_items(
    connection: sqlite3.Connection, slug: str, settings: WakeSettings
) -> dict[str, dict[str, Any]]:
    """Each late item's `late` field, in the current mode's columns, by item id.

    Late is an overlay on `eligible`: a suspended episode keeps its mark, and shows it again once
    its source is back.
    """
    prefix = "dry_run_" if settings.simulated else ""
    return {
        row["item_id"]: {
            "reason": row["reason"],
            "since": row["since"],
            "simulated": settings.simulated,
        }
        for row in connection.execute(
            f"""SELECT e.item_id, e.{prefix}late_reason AS reason, e.{prefix}late_at AS since
                FROM backlog_wake_episodes e JOIN backlog_projection p
                  ON p.workplace=e.workplace AND p.item_id=e.item_id AND p.episode_id=e.episode_id
                WHERE e.workplace=? AND p.rule='eligible' AND e.{prefix}late_reason IS NOT NULL""",
            (slug,),
        )
    }
