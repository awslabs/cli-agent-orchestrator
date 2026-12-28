"""Decide about one measured action: refuse, hold, ask or allow. Pure: it reads and sends nothing.

The order is fixed. What must not go out comes before a stop, and what a person must always see
comes before every rule. So a rule can only replace a question, never a refusal.

The answer is for this moment. Before a send, the action has to be measured, the rules read and the
decision made again.
"""

from dataclasses import dataclass
from typing import Literal

from cli_agent_orchestrator.services.actions.git_facts import is_oid
from cli_agent_orchestrator.services.actions.models import (
    BROAD_PATTERNS,
    MEASURED_KINDS,
    RESERVED_KINDS,
    ActionIntent,
    Measurement,
    RemoteRef,
)
from cli_agent_orchestrator.services.actions.rules import Rule, Rules, is_repository

FILE_GAPS = ("lines_unknown", "content_opaque", "lfs_pointer")
"""A file that can't be read as text. A person can look at it, so this asks; no rule allows it."""


@dataclass(frozen=True)
class Context:
    """What CAO knows besides the measurement. None is unknown, and unknown never allows."""

    stopped: bool = False
    branch_owned: bool | None = None
    """Whether the workplace opened the branch that is pushed to."""
    third_party: bool | None = None
    """Whether the pull request or issue is someone else's."""


@dataclass(frozen=True)
class Decision:
    """``reasons`` are stable codes. ``rule`` is the rule that covers the action, if it counted."""

    answer: Literal["refuse", "hold", "ask", "allow"]
    reasons: tuple[str, ...]
    rule: Rule | None = None


def changed_lines(facts: Measurement) -> int | None:
    """Added and deleted lines together. None if any file has no count."""
    if facts.diff is None or facts.diff.added is None or facts.diff.deleted is None:
        return None
    return facts.diff.added + facts.diff.deleted


def _is_measured(intent: ActionIntent, facts: Measurement, gaps: set[str]) -> bool:
    """Whether each needed fact is there, whatever the reasons say. Only ``gaps`` may be open."""
    base, destination = facts.remote.base, facts.remote.destination
    if intent.kind == "push_branch":
        target = is_oid(destination.tip) and facts.fast_forward is True
    else:
        target = destination == RemoteRef("absent") and facts.remote.pull_request == "none"
    ends = is_oid(facts.head_oid) and is_oid(base.tip) and base.tip == facts.base_oid
    if not (target and ends and facts.base_source == "github" and facts.diff and facts.history):
        return False
    unread = facts.history.reasons
    only_gaps = all(reason.effect == "incomplete" and reason.code in gaps for reason in unread)
    scanned = facts.scan_complete or bool(unread) and only_gaps
    counted = changed_lines(facts) is not None or "lines_unknown" in gaps
    return scanned and counted and facts.history.commits is not None


def decide(intent: ActionIntent, facts: Measurement, rules: Rules, context: Context) -> Decision:
    """The answer for ``intent``. The first step that has a reason gives it."""
    found = [reason.code for reason in facts.reasons if reason.effect != "notice"]
    missing = [reason.code for reason in facts.reasons if reason.effect == "incomplete"]
    gaps = [code for code in missing if code in FILE_GAPS]  # As a blocker, the same code refuses.
    if facts.intent != intent:
        found.append("facts_mismatch")
    if rules.workplace != intent.workplace:
        found.append("rules_mismatch")
    if not (is_repository(intent.base_repo) and is_repository(intent.push_repo)):
        found.append("target_invalid")
    if intent.kind not in MEASURED_KINDS + RESERVED_KINDS:
        found.append("kind_locked")
    exact = any(finding.pattern not in BROAD_PATTERNS for finding in facts.findings)
    if exact and "secret_found" not in found:
        found.append("secret_found")
    if intent.kind == "push_branch" and context.branch_owned is not True:
        known = context.branch_owned is not None
        found.append("branch_not_owned" if known else "branch_owner_unknown")
    if found == gaps and intent.kind in MEASURED_KINDS:
        if not _is_measured(intent, facts, set(gaps)):
            found.append("not_measured")
    if found != gaps:
        return Decision("refuse", tuple(found))

    if context.stopped:
        return Decision("hold", ("stopped",))

    ask = ["possible_secret"] if facts.findings else []  # An exact pattern has refused above.
    ask += ["protected_path"] if facts.protected else []
    if intent.kind in RESERVED_KINDS and context.third_party is not False:
        ask.append("third_party")
    if ask or gaps:
        return Decision("ask", (*ask, *gaps))

    if rules.status != "confirmed":
        return Decision("ask", (f"rules_{rules.status}",))
    # A kind without a measurement of its own is never allowed.
    measured = intent.kind in MEASURED_KINDS
    rule = next((rule for rule in rules.active if measured and rule.covers(intent)), None)
    if rule is None:
        return Decision("ask", ("no_rule",))
    lines = changed_lines(facts)
    if rule.max_lines is not None and (lines is None or lines > rule.max_lines):
        return Decision("ask", ("over_limit",), rule)
    return Decision("allow", ("rule_matched",), rule)
