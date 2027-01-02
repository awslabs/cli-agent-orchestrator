"""Read the state of the target from GitHub: one GraphQL query through the user's own ``gh``.

The query sends the repository and the ref names, never the title, the body or a commit. Anything
but a full answer about the repository that was asked for leaves the facts unknown.
"""

import json
import os
from typing import Any, Literal

from cli_agent_orchestrator.services.actions.git_facts import is_oid
from cli_agent_orchestrator.services.actions.models import (
    ActionIntent,
    Reason,
    RemoteFacts,
    RemoteRef,
)
from cli_agent_orchestrator.utils.git import GitFailure, run_git

GH_TIMEOUT_SECONDS = 30.0
# Update checks and telemetry would be more requests.
QUIET_GH = {
    "GH_PROMPT_DISABLED": "1",
    "GH_NO_UPDATE_NOTIFIER": "1",
    "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
    "GH_TELEMETRY": "false",
}
_QUERY = """
query($owner: String!, $name: String!, $base: String!, $destination: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    id
    nameWithOwner
    base: ref(qualifiedName: $base) { target { oid } }
    destination: ref(qualifiedName: $destination) { target { oid } }
    pullRequests(states: OPEN, headRefName: $branch, first: 100) {
      nodes { isCrossRepository }
      pageInfo { hasNextPage }
    }
  }
}
"""


def _unknown(code: str, detail: str) -> RemoteFacts:
    return RemoteFacts(reasons=(Reason(code, "incomplete", detail),))


def _ref(node: Any) -> RemoteRef:
    if node is None:
        return RemoteRef("absent")
    oid = node["target"]["oid"]
    if not is_oid(oid):
        raise ValueError("not an object id")
    return RemoteRef("present", oid)


def read_target(intent: ActionIntent, gh: str = "gh", account: bool = False) -> RemoteFacts:
    """The base ref, the destination ref and an open pull request from it, in one read by ``gh``.

    ``account`` also asks whose login ``gh`` uses.
    """
    owner, name = intent.base_repo.split("/")
    fields = {
        "query": _QUERY.replace("{\n", "{\n  viewer { login }\n", 1) if account else _QUERY,
        "owner": owner,
        "name": name,
        "base": f"refs/heads/{intent.base_ref}",
        "destination": f"refs/heads/{intent.destination_ref}",
        "branch": intent.destination_ref,
    }
    args = ["graphql", "--hostname", intent.host]
    for key, value in fields.items():
        args += ["--raw-field", f"{key}={value}"]  # Raw: a value such as @file stays text.
    # ``run_git`` is the bounded runner that never raises; the prefix names the program.
    outcome = run_git(
        args,
        prefix=(gh, "api"),
        env={**os.environ, **QUIET_GH},
        timeout=GH_TIMEOUT_SECONDS,
        new_session=True,
        output="bytes",
        max_output=1024 * 1024,
    )
    if isinstance(outcome, GitFailure):
        return _unknown("github_unavailable", f"gh could not be used: {outcome.kind}")
    if outcome.returncode != 0:
        return _unknown(
            "github_read_failed",
            f"gh failed with exit code {outcome.returncode}. Check the repository name and "
            "`gh auth status`.",
        )
    try:
        reply = json.loads(outcome.stdout)
        if reply.get("errors"):
            return _unknown("github_read_failed", "GitHub answered with an error")
        repository = reply["data"]["repository"]
        if repository["nameWithOwner"].lower() != intent.base_repo.lower():
            return _unknown("repository_mismatch", "GitHub answered for another repository")
        repository_id = repository["id"]
        if not isinstance(repository_id, str) or not repository_id:
            raise ValueError("not an id")
        login = (reply["data"].get("viewer") or {}).get("login") if account else None
        nameless: tuple[Reason, ...] = ()
        if account and not (isinstance(login, str) and login):
            login, detail = None, "GitHub did not say which account gh uses"
            nameless = (Reason("account_unknown", "incomplete", detail),)
        base, destination = _ref(repository["base"]), _ref(repository["destination"])
        nodes = repository["pullRequests"]["nodes"]
        more = repository["pullRequests"]["pageInfo"]["hasNextPage"]
        crosses = [node["isCrossRepository"] for node in nodes]
        if not isinstance(nodes, list) or any(type(flag) is not bool for flag in [more, *crosses]):
            raise ValueError("not a list of true and false")
        own = not all(crosses)
        if more and not own:
            cut_off = _unknown("github_truncated", "GitHub listed only some pull requests")
            reasons = (*cut_off.reasons, *nameless)
            return RemoteFacts(base, destination, "unknown", reasons, repository_id, login)
        pull_request: Literal["open", "none"] = "open" if own else "none"
        return RemoteFacts(base, destination, pull_request, nameless, repository_id, login)
    except (ValueError, KeyError, TypeError, AttributeError):
        return _unknown("github_reply_invalid", "GitHub's answer was not in the expected form")
