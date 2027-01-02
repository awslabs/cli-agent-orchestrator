"""Measure an outward action. It reads, and sends nothing.

What can't be measured is reported as unknown, with the reason. The caller chooses the readers:
``remote_reader`` is None for an offline check.
"""

from collections.abc import Callable
from typing import Literal

from cli_agent_orchestrator.services.actions.git_facts import LocalRepository
from cli_agent_orchestrator.services.actions.models import (
    BROAD_PATTERNS,
    GITHUB_HOST,
    MEASURED_KINDS,
    ActionIntent,
    Effect,
    Finding,
    Measurement,
    Reason,
    RemoteFacts,
    Unmeasured,
)
from cli_agent_orchestrator.services.actions.text import find_patterns


def _unsupported(intent: ActionIntent) -> Reason | None:
    if intent.kind not in MEASURED_KINDS:
        return Reason("kind_not_supported", "incomplete", "this action is not supported yet")
    if intent.host != GITHUB_HOST:
        return Reason("host_not_supported", "incomplete", f"only {GITHUB_HOST} is supported yet")
    if intent.push_repo.lower() != intent.base_repo.lower():
        return Reason("fork_not_supported", "incomplete", "a fork is not supported yet")
    return None


def _scan_intent(intent: ActionIntent) -> list[Finding]:
    names = (intent.base_repo, intent.push_repo, intent.base_ref, intent.destination_ref)
    hits = sorted({name for text in names for name, _ in find_patterns(text)})
    return [
        *(Finding(name, "target") for name in hits),
        *(Finding(name, "title", line=line) for name, line in find_patterns(intent.title or "")),
        *(Finding(name, "body", line=line) for name, line in find_patterns(intent.body or "")),
    ]


def measure_action(
    intent: ActionIntent,
    repo_reader: LocalRepository,
    remote_reader: Callable[[ActionIntent], RemoteFacts] | None,
    *,
    local_base: str | None = None,
    from_base: bool = False,
) -> Measurement:
    """Everything that could be read about ``intent``, and a reason for each fact that couldn't.

    ``local_base`` names a local revision to compare with when GitHub's base can't be used. With
    ``from_base`` all commits that the base lacks count, also if GitHub's branch has them already.
    """
    if unsupported := _unsupported(intent):
        return Measurement((unsupported,), intent=intent)
    reasons: dict[str, Reason] = {}

    def note(code: str, effect: Effect, detail: str) -> None:
        reasons.setdefault(code, Reason(code, effect, detail))

    findings = _scan_intent(intent)
    remote = RemoteFacts()
    if remote_reader is None:
        note("offline", "incomplete", "GitHub was not asked; add --online for one read")
    elif any(finding.source == "target" for finding in findings):
        note("target_not_checked", "incomplete", "GitHub was not asked: a name looks like a secret")
    else:
        remote = remote_reader(intent)
        reasons.update({reason.code: reason for reason in remote.reasons})
        known_refs = remote.base.is_known and remote.destination.is_known
        if not remote.reasons and not (known_refs and remote.pull_request != "unknown"):
            note("github_reply_invalid", "incomplete", "GitHub's answer leaves something open")

    head = base = fast_forward = diff = history = None
    base_source: Literal["github", "local"] | None = None
    scan_complete = False
    try:
        if repo_reader.shallow:
            note("history_shallow", "incomplete", "older commits are not here and were not scanned")
        head = repo_reader.resolve_head(intent.head)

        if remote.base.state == "absent":
            note("base_absent", "incomplete", "the base branch is not on GitHub")
        elif remote.base.tip and repo_reader.has_commit(remote.base.tip):
            base, base_source = remote.base.tip, "github"
        elif remote.base.tip:
            note("base_not_local", "incomplete", "fetch first: GitHub's base commit is not here")
        if base is None and local_base:
            base, base_source = repo_reader.resolve_head(local_base), "local"
            detail = "what the local base holds was not scanned; GitHub may lack some of it"
            note("base_assumed", "incomplete", detail)
        if base is None:
            note("base_unknown", "incomplete", "no base to compare with; use --local-base")

        known = [base] if base else []
        tip = None if from_base else remote.destination.tip
        if tip and repo_reader.has_commit(tip):
            known.append(tip)
            if intent.kind == "push_branch":
                fast_forward = repo_reader.is_ancestor(tip, head)
        elif tip:
            note("destination_not_local", "incomplete", "fetch first: the branch moved on GitHub")

        if base and not repo_reader.shallow:
            try:
                diff = repo_reader.measure_review_diff(base, head)
            except Unmeasured as error:  # The scan can still be done.
                reasons.setdefault(error.reason.code, error.reason)
        if diff and diff.uncounted:
            note("lines_unknown", "incomplete", "some changed files have no line count")
        if diff and diff.renames_cut:
            note("rename_limit", "incomplete", "too many files to find all renames; lines may drop")
        history = repo_reader.scan_outgoing_history(head, known)
        findings += history.findings
        reasons.update({reason.code: reason for reason in history.reasons})
        # Nothing was left out that GitHub is not known to have.
        scan_complete = not (repo_reader.shallow or base_source == "local" or history.reasons)
    except Unmeasured as error:
        reasons.setdefault(error.reason.code, error.reason)

    if any(finding.pattern not in BROAD_PATTERNS for finding in findings):
        note("secret_found", "blocker", "remove it, also from the commits that hold it")
    if any(finding.pattern in BROAD_PATTERNS for finding in findings):
        detail = "this looks like a secret, but can be ordinary code; look at each place listed"
        note("possible_secret", "notice", detail)
    if intent.kind == "push_branch":
        if remote.destination.state == "absent":
            note("destination_absent", "blocker", "the branch is not on GitHub yet")
        if fast_forward is False:
            note("non_fast_forward", "blocker", "GitHub's branch has commits that the head lacks")
    else:
        if remote.destination.state == "present":
            note("destination_exists", "blocker", "the branch is already on GitHub")
        if remote.pull_request == "open":
            note("pull_request_exists", "blocker", "the branch already has an open pull request")
    protected = {*(diff.protected if diff else ()), *(history.protected if history else ())}
    if protected:
        note("protected_path", "notice", "changes .github, which can change what CI may do")
    return Measurement(
        tuple(reasons.values()),
        remote,
        head,
        base,
        base_source,
        local_base if base_source == "local" else None,
        fast_forward,
        diff,
        history,
        tuple(findings),
        tuple(sorted(protected)),
        scan_complete,
        intent,
    )
