"""Save what an agent wants to send, and look at it again later. Nothing here sends anything."""

import os
import shlex
import sqlite3
import time
from contextlib import suppress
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

# What an intent and a row call by the same name.
_SHARED = ("workplace", "kind", "base_ref", "destination_ref", "title", "body")


@dataclass(frozen=True)
class Proposal:
    """What was measured and decided. ``action`` is None if nothing was saved."""

    result: Measurement
    rules: Rules
    decision: Decision
    action: store.Action | None = None
    is_new: bool = False
    new_base: str | None = None
    """Where the base is on GitHub now, if it moved since a waiting proposal was saved."""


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


def _that_waits(action: store.Action, rules: Rules, now: RemoteFacts) -> Proposal:
    """The answer for a proposal that waits already: what was saved, not what was measured now."""
    result = look_at(action)[0]
    assert result.intent is not None  # Set in every case there.
    decision = decide(result.intent, result, rules, Context())
    if decision.answer == "refuse":  # A person has it already, so only a person can refuse it.
        decision = replace(decision, answer="ask")
    moved = now.base.tip if now.base.tip != action.base_oid else None
    return Proposal(result, rules, decision, action, new_base=moved)


def propose(intent: ActionIntent, directory: str) -> Proposal:
    """Copy, measure and save ``intent`` from the clone in ``directory``, if nothing refuses it.

    The commits are measured in the copy, so what is saved is what was measured. A rule never makes
    a difference here: whatever isn't refused waits for a person.
    """
    rules = load_rules(intent.workplace)

    def answer(result: Measurement) -> Proposal:
        return Proposal(result, rules, decide(intent, result, rules, Context()))

    store.expire()
    snapshot.sweep(store.is_waiting)
    saving: Proposal | None = None
    try:
        git, gh = find_program("git"), find_program("gh")
        with LocalRepository(directory, git) as clone:
            intent = replace(intent, head=clone.resolve_head(intent.head))
            with snapshot.create_snapshot(clone, intent.workplace) as action_id:
                folder = snapshot.snapshot_path(intent.workplace, action_id)
                with LocalRepository(str(folder), git) as repository:
                    result = measure_action(intent, repository, lambda it: read_target(it, gh))
                    wanted = store.Action(
                        id=action_id,
                        repo=intent.base_repo,
                        repo_id=result.remote.repository_id or "",
                        base_oid=result.base_oid or "",
                        head_oid=intent.head,
                        launch_id=_launch_id(),
                        created_at=int(time.time()),
                        **{name: getattr(intent, name) for name in _SHARED},
                    )
                    # Before anything can refuse: GitHub may have moved since the first time.
                    if found := store.find_same(wanted):
                        return _that_waits(found, rules, result.remote)
                    proposal = answer(_for_the_proposer(intent, result))
                    if proposal.decision.answer == "refuse":
                        return proposal
                    repository.copy_outgoing(wanted.head_oid, wanted.base_oid)
                saving = replace(proposal, action=wanted, is_new=True)
                saved = store.save(wanted)
                return saving if saved == wanted else _that_waits(saved, rules, result.remote)
    except Unmeasured as error:
        return answer(Measurement((error.reason,), intent=intent))
    except (sqlite3.Error, OSError):
        # The row may be there all the same. Then the proposal is saved.
        if saving is None or not store.was_saved(action_id):
            raise
        return saving
    finally:
        # The rows decide which copies stay, also after an interrupt. If they can't be read now,
        # the next command does it.
        with suppress(sqlite3.Error, OSError):
            snapshot.sweep(store.is_waiting)


def look_at(action: store.Action) -> tuple[Measurement, list[tuple[str, str]]]:
    """Measure a waiting proposal again from its copy, and list its commits: id and first line.

    GitHub isn't asked: its state is the one that was read for the proposal. If the copy, or the
    history that it borrows, can't be read, the measurement has only what was saved, and the reason.
    """
    shared = {name: getattr(action, name) for name in _SHARED}
    repo, head = action.repo, action.head_oid
    intent = ActionIntent(host=GITHUB_HOST, base_repo=repo, push_repo=repo, head=head, **shared)
    base = RemoteRef("present", action.base_oid)
    then = RemoteFacts(base, RemoteRef("absent"), "none", repository_id=action.repo_id)
    detail = f"the copy of {action.id} needs the clone that it came from. Reject it, propose again"
    try:
        folder = snapshot.checked_path(action.workplace, action.id)
        with LocalRepository(str(folder), find_program("git")) as repository:
            if not repository.has_commit(action.base_oid):
                raise FileNotFoundError
            result = measure_action(intent, repository, lambda _: then)
            return result, repository.outgoing_commits(head, action.base_oid)
    except FileNotFoundError:
        reason = Reason("objects_missing", "incomplete", detail)
    except Unmeasured as error:
        reason = error.reason
    return Measurement((reason,), then, head, action.base_oid, "github", intent=intent), []
