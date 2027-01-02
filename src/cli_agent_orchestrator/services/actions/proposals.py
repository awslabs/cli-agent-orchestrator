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
from cli_agent_orchestrator.services.actions.transport import fetch_branch

_MOVED = "GitHub's base branch moved while CAO read it; try again"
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
            with snapshot.create_snapshot(clone, intent.workplace, store.is_used) as action_id:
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
        if saving is None or not store.was_saved(wanted):
            raise
        return saving
    finally:
        # The rows decide which copies stay, also after an interrupt. If they can't be read now,
        # the next command does it.
        with suppress(sqlite3.Error, OSError):
            snapshot.sweep(store.is_waiting)


def _read_now(action: store.Action, intent: ActionIntent, gh: str) -> RemoteFacts:
    """GitHub as it is now, if the name still belongs to the repository that was saved."""
    now = read_target(intent, gh, account=True)
    if now.repository_id is None:
        raise Unmeasured(now.reasons[0].code, now.reasons[0].detail)
    if now.repository_id != action.repo_id:
        detail = f"{action.repo} is another repository now than when this was proposed"
        raise Unmeasured("repository_mismatch", detail)
    return now


def _get_base(action: store.Action, tip: str | None, repository: LocalRepository, gh: str) -> bool:
    """Whether the commit ``tip`` of the base branch had to be fetched into the copy."""
    if tip is None:
        raise Unmeasured("base_absent", "the base branch is not on GitHub any more")
    # Without the saved base the clone is gone, and with it the history of any newer one.
    known = action.base_oid if repository.has_commit(action.base_oid) else None
    if known and repository.has_commit(tip):
        return False
    if fetch_branch(repository, action.repo, action.base_ref, gh, known) != tip:
        raise Unmeasured("base_moved", _MOVED)
    return True


def look_at(
    action: store.Action, online: bool = False
) -> tuple[Measurement, list[tuple[str, str]]]:
    """Measure a waiting proposal again from its copy, and list its commits: id and first line.

    ``online`` reads GitHub and compares with its base branch as it is now. Without it, the state of
    GitHub is the one that was read for the proposal. If the copy, or the history that it borrows,
    can't be read, the measurement has only what was saved, and the reason. With ``online`` it never
    has a saved state of GitHub: what this run didn't read there is unknown.
    """
    shared = {name: getattr(action, name) for name in _SHARED}
    repo, head = action.repo, action.head_oid
    intent = ActionIntent(host=GITHUB_HOST, base_repo=repo, push_repo=repo, head=head, **shared)
    base = RemoteRef("present", action.base_oid)
    then = RemoteFacts(base, RemoteRef("absent"), "none", repository_id=action.repo_id)
    detail = f"the copy of {action.id} is not there. Reject the proposal, and propose again"
    if not online:
        detail = f"the copy of {action.id} needs the clone that it came from. Reject it and propose"
        detail += f" again, or run: cao act status {action.id} --online"
    known = RemoteFacts() if online else then
    try:
        with (
            snapshot.open_copy(action.workplace, action.id) as (folder, check),
            LocalRepository(str(folder), find_program("git")) as repository,
        ):

            def read(it: ActionIntent) -> RemoteFacts:
                nonlocal known
                gh = find_program("gh")
                known = _read_now(action, it, gh)
                check()
                if _get_base(action, known.base.tip, repository, gh):
                    check()
                    # The address has only the name, and a fetch can take a while.
                    tip, known = known.base.tip, _read_now(action, it, gh)
                    if known.base.tip != tip:
                        raise Unmeasured("base_moved", _MOVED)
                return known

            if online:
                result = measure_action(intent, repository, read, from_base=True)
                result = _for_the_proposer(intent, result)
            elif repository.has_commit(action.base_oid):
                result = measure_action(intent, repository, lambda _: then)
            else:
                raise FileNotFoundError
            if not (result.history and result.base_oid):
                return result, []
            try:
                return result, repository.outgoing_commits(head, result.base_oid)
            except Unmeasured as error:
                return replace(result, reasons=(*result.reasons, error.reason)), []
    except FileNotFoundError:
        reason = Reason("objects_missing", "incomplete", detail)
    except PermissionError:
        reason = Reason("objects_missing", "incomplete", f"the copy of {action.id} can't be read")
    except Unmeasured as error:
        reason = error.reason
        if reason.code == "repository_mismatch":  # Then nothing that was read is about this one.
            known = RemoteFacts()
        if reason.code == "base_moved":  # Nobody knows where it is now.
            known = replace(known, base=RemoteRef())
    return Measurement((reason,), known, head, known.base.tip, "github", intent=intent), []
