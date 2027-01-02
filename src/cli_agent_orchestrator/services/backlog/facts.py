"""Contained artifact reads and typed backlog acceptance facts."""

import hashlib
import os
import sqlite3
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any, Iterator, cast

from cli_agent_orchestrator.services.done_checks import (
    BACKLOG_KINDS,
    CI_GREEN,
    GIT_CONTAINS,
    GITHUB_KINDS,
    MAX_ARTIFACT_BYTES,
    PERSON_ACCEPTANCE_CHANNEL,
    canonical_hash,
    evaluate_facts,
)
from cli_agent_orchestrator.services.done_checks import git as git_facts
from cli_agent_orchestrator.services.done_checks import validate_check

from .models import (
    GITHUB_CLOCK_SKEW_MS,
    GITHUB_SOURCE_PREFIX,
    LOCAL_OPERATOR,
    GitHubIssue,
    GitHubPullRequest,
    GitHubRecord,
    Hold,
    Result,
    Source,
    Workplace,
    parse_github_wait,
)


@dataclass(frozen=True)
class BacklogItemSubject:
    workplace: str
    item_id: str
    check_hash: str


def validated_hash(check: dict | None, root: str) -> str | None:
    if check is None:
        return None
    try:
        return validate_check(check, root, BACKLOG_KINDS)
    except (OSError, ValueError, RecursionError):
        # Python 3.12 follows links by recursion, so a long chain of them ends in RecursionError.
        return None


def frozen_check_is_valid(check: dict | None, check_hash: str | None, root: str) -> bool:
    return (
        check is not None
        and check_hash is not None
        and canonical_hash(check) == check_hash
        and validated_hash(check, root) == check_hash
    )


def read_artifact(spec: dict, workplace: Workplace) -> dict | None:
    directory_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    with ExitStack() as stack:
        directory = os.open(workplace.root, directory_flags)
        stack.callback(os.close, directory)
        root = os.fstat(directory)
        if (root.st_dev, root.st_ino) != (workplace.root_device, workplace.root_inode):
            return None
        segments = spec["path"].split("/")
        if any(segment in ("", ".", "..") for segment in segments):
            return None
        try:
            for segment in segments[:-1]:
                directory = os.open(segment, directory_flags, dir_fd=directory)
                stack.callback(os.close, directory)
            descriptor = os.open(
                segments[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
        except FileNotFoundError:
            return {"exists": False}
        with os.fdopen(descriptor, "rb") as artifact:
            before = os.fstat(artifact.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_ARTIFACT_BYTES:
                return None
            digest = hashlib.sha256()
            size = 0
            for chunk in iter(lambda: artifact.read(65536), b""):
                size += len(chunk)
                if size > MAX_ARTIFACT_BYTES:
                    return None
                digest.update(chunk)
            after = os.fstat(artifact.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            ):
                return None
            return {"exists": True, "size": size, "sha256": digest.hexdigest()}


def read_git(
    spec: dict, workplace: Workplace, budget: git_facts.GitBudget | None = None
) -> dict | None:
    """Read a git leaf from a repository reached from the pinned root with no symlink."""
    directory_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    with ExitStack() as stack:
        directory = os.open(workplace.root, directory_flags)
        stack.callback(os.close, directory)
        root = os.fstat(directory)
        if (root.st_dev, root.st_ino) != (workplace.root_device, workplace.root_inode):
            git_facts.note_unknown("root_replaced")
            return None
        repo = spec["repo"]
        segments = [] if repo == "." else repo.split("/")
        if any(segment in ("", ".", "..") for segment in segments):
            return None
        try:
            for segment in segments:
                directory = os.open(segment, directory_flags, dir_fd=directory)
                stack.callback(os.close, directory)
        except OSError:
            # A symlink on the way, or a directory that is missing or can't be opened.
            git_facts.note_unknown("repo_unreachable")
            return None
        walked = os.fstat(directory)
        path = os.path.join(workplace.root, *segments)
        # git takes a path: it must still name the directory the walk reached.
        named = os.stat(path, follow_symlinks=False)
        if (named.st_dev, named.st_ino) != (walked.st_dev, walked.st_ino):
            git_facts.note_unknown("repo_moved")
            return None
        return git_facts.read_contains(path, spec["commit"], spec.get("ref", "main"), budget=budget)


def _children(spec: dict) -> list[dict] | None:
    return spec.get("all", spec.get("any"))


def leaves(spec: dict) -> Iterator[dict]:
    children = _children(spec)
    if children is None:
        yield spec
    else:
        for child in children:
            yield from leaves(child)


def github_leaves(spec: dict) -> Iterator[dict]:
    return (leaf for leaf in leaves(spec) if leaf["kind"] in GITHUB_KINDS)


def addressed_to_local_operator(check: dict | None) -> bool:
    return check is not None and any(
        leaf["kind"] == "person_accepted@1" and leaf["who"] == LOCAL_OPERATOR.identity
        for leaf in leaves(check)
    )


def _available_github(source: Source, now: int) -> GitHubRecord | None:
    return source.github if source.github_confirmed and source.available(now) else None


def github_prs(sources: dict[str, Source], now: int) -> dict[tuple[str, int], GitHubPullRequest]:
    return {
        (key.removeprefix(GITHUB_SOURCE_PREFIX), pr.pr): pr
        for key, source in sources.items()
        if (record := _available_github(source, now)) is not None
        for pr in record.facts.prs
    }


def github_wait_satisfied(hold: Hold, sources: dict[str, Source], now: int) -> bool:
    wait = parse_github_wait(hold.ref)
    if wait is None or hold.filed_at is None:
        return False
    kind, repo, number, event = wait
    source = sources.get(GITHUB_SOURCE_PREFIX + repo)
    if source is None:
        return False
    record = _available_github(source, now)
    if record is None:
        return False
    entry: GitHubPullRequest | GitHubIssue | None
    if kind == "pr":
        entry = next((pr for pr in record.facts.prs if pr.pr == number), None)
    else:
        entry = next((issue for issue in record.facts.issues if issue.issue == number), None)
    if entry is None:
        return False
    if event in {"merged", "closed"}:
        return entry.state != "open" and source.observed_at >= hold.filed_at
    answered_at = getattr(entry, f"{event}_at")
    latest_answer = min(now, source.generation + GITHUB_CLOCK_SKEW_MS)
    return answered_at is not None and hold.filed_at < answered_at <= latest_answer


def github_observation(spec: dict, pr: GitHubPullRequest | None) -> dict | None:
    if pr is None or (spec["kind"] == CI_GREEN and pr.ci is None):
        return None
    return {"state": pr.state, "base": pr.base, "ci": pr.ci}


def pending_github(spec: dict, observed: Any) -> Iterator[tuple[str, Any]]:
    """GitHub leaves that can still change the result: none under a node that passes."""
    children = _children(spec)
    if children is not None:
        if evaluate_facts(spec, observed) == "pass":
            return
        for child, fact in zip(children, observed):
            yield from pending_github(child, fact)
    elif spec["kind"] in GITHUB_KINDS and evaluate_facts(spec, observed) != "pass":
        yield spec["kind"], observed


def read_check(
    spec: dict,
    workplace: Workplace,
    source_available: bool,
    budget: git_facts.GitBudget | None = None,
    *,
    pull_requests: dict[tuple[str, int], GitHubPullRequest] | None = None,
) -> Any:
    """Read a check's facts. ``budget`` bounds the git reads only."""
    children = _children(spec)
    if children is not None:
        return [
            read_check(child, workplace, source_available, budget, pull_requests=pull_requests)
            for child in children
        ]
    if spec["kind"] == "person_accepted@1" or not source_available:
        return None
    if spec["kind"] in GITHUB_KINDS:
        pr = pull_requests.get((spec["repo"], spec["pr"])) if pull_requests is not None else None
        return github_observation(spec, pr)
    try:
        if spec["kind"] == GIT_CONTAINS:
            return read_git(spec, workplace, budget)
        return read_artifact(spec, workplace)
    except Exception:
        # Fact adapters may fail independently of each other; their inputs are private.
        if spec["kind"] == GIT_CONTAINS:
            git_facts.note_unknown("read_failed")
        return None


def _acceptance(
    connection: sqlite3.Connection, subject: BacklogItemSubject, who: str
) -> dict | None:
    try:
        row = connection.execute(
            """SELECT channel,trust,accepted_at FROM backlog_acceptances
               WHERE workplace=? AND item_id=? AND check_hash=? AND who=?""",
            (subject.workplace, subject.item_id, subject.check_hash, who),
        ).fetchone()
    except sqlite3.Error:
        return None
    if (
        row is None
        or who != LOCAL_OPERATOR.identity
        or (row["channel"], row["trust"]) != (LOCAL_OPERATOR.channel, LOCAL_OPERATOR.trust)
    ):
        return {"accepted": False}
    return {
        "who": who,
        "channel": PERSON_ACCEPTANCE_CHANNEL,
        "trust": row["trust"],
        "accepted_at": row["accepted_at"],
    }


def with_acceptances(
    connection: sqlite3.Connection, subject: BacklogItemSubject, spec: dict, observed: Any
) -> Any:
    """``observed`` with each person leaf, which no source reads, filled from its acceptance."""
    children = _children(spec)
    if children is not None:
        return [
            with_acceptances(connection, subject, child, fact)
            for child, fact in zip(children, observed)
        ]
    if spec["kind"] == "person_accepted@1":
        return _acceptance(connection, subject, spec["who"])
    return observed


def evaluate(
    connection: sqlite3.Connection,
    subject: BacklogItemSubject,
    spec: dict,
    observed: Any,
    *,
    source_available: bool,
) -> tuple[Result, dict[str, int], bool]:
    counts = {"pass": 0, "fail": 0, "unknown": 0}
    missing = False

    def adapt(node: dict, value: Any) -> Any:
        nonlocal missing
        children = _children(node)
        if children is not None:
            return [adapt(child, fact) for child, fact in zip(children, value)]
        if node["kind"] == "person_accepted@1":
            value = _acceptance(connection, subject, node["who"])
        elif not source_available:
            value = None
        counts[evaluate_facts(node, value)] += 1
        missing = missing or value is None
        return value

    return cast(Result, evaluate_facts(spec, adapt(spec, observed))), counts, missing
