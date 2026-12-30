"""Save what an agent wants to send, and look at it again later. Nothing here sends anything."""

import os
import shlex
import time
from dataclasses import dataclass, replace

from cli_agent_orchestrator.services.actions import snapshot, store
from cli_agent_orchestrator.services.actions.decision import Context, Decision, decide
from cli_agent_orchestrator.services.actions.git_facts import LocalRepository
from cli_agent_orchestrator.services.actions.github_facts import read_target
from cli_agent_orchestrator.services.actions.measure import measure_action
from cli_agent_orchestrator.services.actions.models import (
    GITHUB_HOST,
    ActionIntent,
    Measurement,
    Reason,
    RemoteFacts,
    RemoteRef,
    Unmeasured,
)
from cli_agent_orchestrator.services.actions.programs import find_program
from cli_agent_orchestrator.services.actions.rules import Rules, load_rules
from cli_agent_orchestrator.services.actions.text import printable


@dataclass(frozen=True)
class Proposal:
    """What was measured and decided. ``action`` is None if nothing was saved."""

    result: Measurement
    rules: Rules
    decision: Decision
    action: store.Action | None = None
    is_new: bool = False


def _launch_id() -> int | None:
    """The launch that asks, as its terminal says. A label for people, not a proof."""
    from cli_agent_orchestrator.clients.database import get_newest_open_launch_ids

    terminal = os.environ.get("CAO_TERMINAL_ID")
    return get_newest_open_launch_ids([terminal]).get(terminal) if terminal else None


def _for_the_proposer(intent: ActionIntent, result: Measurement) -> Measurement:
    """The same facts, with the command that helps, and a blocker if nothing would go out."""
    reasons = list(result.reasons)
    for number, reason in enumerate(reasons):
        if reason.code == "base_not_local":
            address = f"https://{intent.host}/{intent.base_repo}.git"
            command = shlex.join(["git", "fetch", address, f"refs/heads/{intent.base_ref}"])
            detail = "GitHub's base commit is not here. Run this, then propose again: "
            reasons[number] = replace(reason, detail=detail + printable(command))
    if result.history and result.history.commits == 0:
        detail = "GitHub's base branch already has these commits"
        reasons.append(Reason("nothing_to_send", "blocker", detail))
    return replace(result, reasons=tuple(reasons))


def propose(intent: ActionIntent, directory: str) -> Proposal:
    """Copy, measure and save ``intent`` from the clone in ``directory``, if nothing refuses it.

    The commits are measured in the copy, so what is saved is what was measured. A rule never makes
    a difference here: whatever isn't refused waits for a person.
    """
    rules = load_rules(intent.workplace)

    def answer(result: Measurement) -> Proposal:
        return Proposal(result, rules, decide(intent, result, rules, Context()))

    snapshot.sweep(store.is_waiting)
    try:
        git, gh = find_program("git"), find_program("gh")
        with LocalRepository(directory, git) as clone:
            intent = replace(intent, head=clone.resolve_head(intent.head))
            with snapshot.create_snapshot(clone, intent.workplace) as copy:
                with LocalRepository(str(copy.path), git) as repository:
                    result = measure_action(intent, repository, lambda it: read_target(it, gh))
                    proposal = answer(_for_the_proposer(intent, result))
                    if proposal.decision.answer == "refuse":
                        return proposal
                    # Not refused, so these three were read.
                    base, head = str(result.base_oid), str(result.head_oid)
                    repository.copy_outgoing(head, base)
                wanted = store.Action(
                    id=copy.id,
                    workplace=intent.workplace,
                    kind=intent.kind,
                    repo=intent.base_repo,
                    repo_id=str(result.remote.repository_id),
                    base_ref=intent.base_ref,
                    base_oid=base,
                    destination_ref=intent.destination_ref,
                    head_oid=head,
                    title=intent.title,
                    body=intent.body,
                    launch_id=_launch_id(),
                    created_at=int(time.time()),
                )
                saved = store.save(wanted)
                copy.kept = saved.id == copy.id
                return replace(proposal, action=saved, is_new=copy.kept)
    except Unmeasured as error:
        return answer(Measurement((error.reason,), intent=intent))


def look_at(action: store.Action) -> tuple[Proposal, list[tuple[str, str]]]:
    """Measure a waiting proposal again from its copy, and list its commits: id and first line.

    GitHub isn't asked: its state is the one that was read for the proposal. Raises
    :class:`Unmeasured` if the copy, or the history that it borrows, can't be read.
    """
    intent = ActionIntent(
        action.workplace,
        action.kind,
        GITHUB_HOST,
        action.repo,
        action.base_ref,
        action.repo,
        action.destination_ref,
        action.head_oid,
        action.title,
        action.body,
    )
    base = RemoteRef("present", action.base_oid)
    then = RemoteFacts(base, RemoteRef("absent"), "none", repository_id=action.repo_id)
    folder = snapshot.snapshot_path(action.workplace, action.id)
    with LocalRepository(str(folder), find_program("git")) as repository:
        if not (folder.is_dir() and repository.has_commit(action.base_oid)):
            detail = (
                "their copy needs the clone that they came from. Reject this and propose it again"
            )
            raise Unmeasured("objects_missing", detail)
        result = measure_action(intent, repository, lambda _: then)
        commits = repository.outgoing_commits(action.head_oid, action.base_oid)
    rules = load_rules(action.workplace)
    return Proposal(result, rules, decide(intent, result, rules, Context())), commits
