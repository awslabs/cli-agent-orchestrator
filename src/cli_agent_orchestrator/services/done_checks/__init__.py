"""Closed, versioned completion checks: read facts, evaluate purely, persist elsewhere."""

import hashlib
import json
import os
import re
import stat
from pathlib import Path

from cli_agent_orchestrator.utils.agent_profiles import _path_exists

MAX_DEPTH = 3
MAX_LEAVES = 16
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
CORE_KINDS = frozenset({"artifact_present@1", "person_accepted@1"})
GIT_CONTAINS = "git_contains@1"
PR_MERGED = "pr_merged@1"
CI_GREEN = "ci_green@1"
GITHUB_KINDS = frozenset({PR_MERGED, CI_GREEN})
# Backlog items also accept the git and GitHub leaves. Task records keep CORE_KINDS.
BACKLOG_KINDS = CORE_KINDS | {GIT_CONTAINS} | GITHUB_KINDS
MAX_GITHUB_NUMBER = 9_999_999
MAX_REPO_PATH = 1024
MAX_BRANCH_NAME = 200
_COMMIT = re.compile(r"[0-9a-f]{40}")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]+")
_GITHUB_REPO = re.compile(r"[a-z0-9_-][a-z0-9._-]*/[a-z0-9._-]+")
PERSON_ACCEPTANCE_CHANNEL = "cli"
APPROVAL_POLICY = "owner_or_cli"


def canonical_hash(spec: dict) -> str:
    return hashlib.sha256(
        json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _contained(path: str, working_directory: Path) -> Path:
    if not path or Path(path).is_absolute():
        raise ValueError("artifact path must be relative")
    root = os.path.realpath(working_directory)
    candidate = os.path.realpath(os.path.join(root, path))
    if candidate == root:
        checked = root
    elif candidate.startswith(root + os.sep):
        checked = candidate
    else:
        raise ValueError("artifact path escapes working directory")
    return Path(checked)


def valid_branch(name: object) -> bool:
    """A strict subset of ``git check-ref-format`` for a name read only as ``refs/heads/<name>``."""
    if not isinstance(name, str) or not 0 < len(name) <= MAX_BRANCH_NAME:
        return False
    if not _BRANCH.fullmatch(name) or name.startswith("-") or ".." in name:
        return False
    # A full ref name or HEAD would be read as refs/heads/refs/... or refs/heads/HEAD: refuse it.
    if name.startswith("refs/") or name == "HEAD":
        return False
    if name.endswith(".") or any(
        not part or part.startswith(".") or part.endswith(".lock") for part in name.split("/")
    ):
        return False
    return True


def valid_repo_path(repo: object) -> bool:
    """``.`` or relative segments, none empty, ``.`` or ``..``, with no control character.

    No path separator either (``:`` on POSIX): git splits ``GIT_CEILING_DIRECTORIES`` on it.
    """
    if not isinstance(repo, str) or not 0 < len(repo) <= MAX_REPO_PATH:
        return False
    if any(ord(char) < 32 or ord(char) == 127 for char in repo) or os.pathsep in repo:
        return False
    return repo == "." or all(part not in ("", ".", "..") for part in repo.split("/"))


def valid_github_repo(repo: object) -> bool:
    return (
        isinstance(repo, str)
        and len(repo) <= 110
        and _GITHUB_REPO.fullmatch(repo) is not None
        and repo.split("/")[1] not in {".", ".."}
    )


def _validate_git(node: dict, working_directory: Path) -> None:
    if set(node) - {"kind", "repo", "commit", "ref"}:
        raise ValueError("unknown git fields")
    if not valid_repo_path(node.get("repo")):
        raise ValueError("invalid git repo path")
    _contained(node["repo"], working_directory)
    commit = node.get("commit")
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ValueError("git commit must be a full sha")
    if "ref" in node and not valid_branch(node["ref"]):
        raise ValueError("invalid git branch name")


def _validate_github(node: dict) -> None:
    allowed = {"kind", "repo", "pr"}
    if node["kind"] == PR_MERGED:
        allowed.add("base")
    if set(node) - allowed or ("base" in node and not valid_branch(node["base"])):
        raise ValueError("invalid GitHub check fields")
    number = node.get("pr")
    if (
        not valid_github_repo(node.get("repo"))
        or type(number) is not int
        or not (1 <= number <= MAX_GITHUB_NUMBER)
    ):
        raise ValueError("invalid GitHub repository or pull request number")


def validate_check(
    spec: dict, working_directory: str | Path, kinds: frozenset[str] = CORE_KINDS
) -> str:
    """Reject unknown kinds, fields, malformed trees and paths outside the workdir."""
    leaf_count = 0

    def visit(node: dict, depth: int) -> None:
        nonlocal leaf_count
        if not isinstance(node, dict) or depth > MAX_DEPTH:
            raise ValueError("invalid check depth or shape")
        if "all" in node or "any" in node:
            if len(node) != 1:
                raise ValueError("combinator has unknown fields")
            children = next(iter(node.values()))
            if not isinstance(children, list) or not children:
                raise ValueError("combinator requires checks")
            for child in children:
                visit(child, depth + 1)
            return
        kind = node.get("kind")
        if not isinstance(kind, str) or kind not in kinds:
            raise ValueError("unsupported check kind")
        leaf_count += 1
        if leaf_count > MAX_LEAVES:
            raise ValueError("too many checks")
        if kind == "artifact_present@1":
            if set(node) - {"kind", "path", "sha256", "min_bytes"}:
                raise ValueError("unknown artifact fields")
            if not isinstance(node.get("path"), str):
                raise ValueError("artifact path required")
            _contained(node["path"], Path(working_directory))
            if "sha256" in node and (
                not isinstance(node["sha256"], str)
                or len(node["sha256"]) != 64
                or any(char not in "0123456789abcdef" for char in node["sha256"])
            ):
                raise ValueError("invalid sha256")
            if "min_bytes" in node and (
                type(node["min_bytes"]) is not int or node["min_bytes"] < 0
            ):
                raise ValueError("invalid min_bytes")
        elif kind == GIT_CONTAINS:
            _validate_git(node, Path(working_directory))
        elif kind in GITHUB_KINDS:
            _validate_github(node)
        else:
            if set(node) != {"kind", "who", "ask"} or not all(
                isinstance(node[field], str) and 0 < len(node[field]) <= 200
                for field in ("who", "ask")
            ):
                raise ValueError("person acceptance requires who and short ask")

    visit(spec, 1)
    return canonical_hash(spec)


def read_facts(spec: dict, working_directory: str | Path, conn, task_id: str):
    """Read only evidence metadata; an unreadable source produces unknown."""
    if "all" in spec or "any" in spec:
        return [
            read_facts(child, working_directory, conn, task_id)
            for child in next(iter(spec.values()))
        ]
    if spec["kind"] == "person_accepted@1":
        if conn is None:
            return None
        # Only an acceptance of the current assignment and its latest report counts; older rows
        # stay for history.
        row = conn.execute(
            "SELECT who, channel, trust, created_at FROM task_assignment_acceptances "
            "WHERE task_id=? AND who=? AND assignment_id=? AND report_id=?",
            (
                task_id,
                spec["who"],
                current_assignment(conn, task_id),
                current_report(conn, task_id),
            ),
        ).fetchone()
        return (
            dict(zip(("who", "channel", "trust", "accepted_at"), row))
            if row
            else {"accepted": False}
        )
    try:
        path = _contained(spec["path"], Path(working_directory))
        if not _path_exists(path):
            return {"exists": False}
        digest = hashlib.sha256()
        size = 0
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as artifact:
            details = os.fstat(artifact.fileno())
            if not stat.S_ISREG(details.st_mode) or details.st_size > MAX_ARTIFACT_BYTES:
                return None
            for chunk in iter(lambda: artifact.read(65536), b""):
                size += len(chunk)
                if size > MAX_ARTIFACT_BYTES:
                    return None
                digest.update(chunk)
        return {"exists": True, "size": size, "sha256": digest.hexdigest()}
    except (OSError, ValueError):
        return None


def current_assignment(conn, task_id: str) -> str | None:
    """The id of the task's latest ``task.assigned`` history row: always present once assigned."""
    row = conn.execute(
        "SELECT id FROM task_events WHERE task_id=? AND kind='task.assigned' "
        "ORDER BY rowid DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    return row[0] if row else None


def current_report(conn, task_id: str) -> str | None:
    """The id of the task's latest ``task.status_reported`` history row: new on every report."""
    row = conn.execute(
        "SELECT id FROM task_events WHERE task_id=? AND kind='task.status_reported' "
        "ORDER BY rowid DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    return row[0] if row else None


def baseline_facts(spec: dict, working_directory: str | Path):
    """Per artifact leaf, its path, whether it exists and its hash, read as evaluation reads it.

    Person leaves are ``None``. A leaf that cannot be hashed records ``exists`` and ``sha256`` as
    ``None``, so it can later only evaluate ``unknown``.
    """
    if "all" in spec or "any" in spec:
        return [baseline_facts(child, working_directory) for child in next(iter(spec.values()))]
    if spec["kind"] != "artifact_present@1":
        return None
    try:
        facts = read_facts(spec, working_directory, None, "")
    except Exception:
        facts = None
    if facts is None:
        return {"path": spec["path"], "exists": None, "sha256": None}
    return {"path": spec["path"], "exists": facts["exists"], "sha256": facts.get("sha256")}


def baseline_leaves(baseline) -> list[dict]:
    """Flatten a baseline tree to its artifact leaves, in check order."""
    if isinstance(baseline, list):
        return [leaf for child in baseline for leaf in baseline_leaves(child)]
    return [baseline] if isinstance(baseline, dict) else []


def with_baseline(spec: dict, facts, baseline):
    """Attach each artifact leaf's first-assignment baseline to its current facts.

    No baseline (a task assigned before baselines existed) leaves the facts unchanged. A baseline
    that does not match the check's shape makes the leaf unknown.
    """
    if baseline is None:
        return facts
    if "all" in spec or "any" in spec:
        children = next(iter(spec.values()))
        if not isinstance(facts, list) or not isinstance(baseline, list):
            return None
        if len(facts) != len(children) or len(baseline) != len(children):
            return None
        return [
            with_baseline(child, fact, base) for child, fact, base in zip(children, facts, baseline)
        ]
    if spec["kind"] != "artifact_present@1" or not isinstance(facts, dict):
        return facts
    if not isinstance(baseline, dict) or baseline.get("path") != spec["path"]:
        return None
    return {
        **facts,
        "baseline": {"exists": baseline.get("exists"), "sha256": baseline.get("sha256")},
    }


def accepted_facts(spec: dict, facts, conn, task_id: str):
    if "all" in spec or "any" in spec:
        return [
            accepted_facts(child, fact, conn, task_id)
            for child, fact in zip(next(iter(spec.values())), facts)
        ]
    if spec["kind"] == "person_accepted@1":
        return read_facts(spec, ".", conn, task_id)
    return facts


def evaluate_facts(spec: dict, facts) -> str:
    """Pure tri-state evaluation; unknown can never satisfy a check."""
    if "all" in spec or "any" in spec:
        operator, children = next(iter(spec.items()))
        if not isinstance(facts, list) or len(facts) != len(children):
            return "unknown"
        results = [evaluate_facts(child, fact) for child, fact in zip(children, facts)]
        if operator == "all":
            return "fail" if "fail" in results else "unknown" if "unknown" in results else "pass"
        return "pass" if "pass" in results else "unknown" if "unknown" in results else "fail"
    if facts is None or not isinstance(facts, dict):
        return "unknown"
    if spec["kind"] == "person_accepted@1":
        return (
            "pass"
            if facts.get("who") == spec["who"] and facts.get("channel") == PERSON_ACCEPTANCE_CHANNEL
            else "fail"
        )
    if spec["kind"] == GIT_CONTAINS:
        # Only a read that reached the ref decides; anything else is unknown, never false.
        if facts.get("contains") is True:
            return "pass"
        if facts.get("contains") is False or facts.get("commit_present") is False:
            return "fail"
        return "unknown"
    if spec["kind"] == PR_MERGED:
        state = facts.get("state")
        if state == "closed":
            return "fail"
        if state == "merged":
            base = hashlib.sha256(spec.get("base", "main").encode()).hexdigest()[:16]
            return "pass" if facts.get("base") == base else "fail"
        return "unknown"
    if spec["kind"] == CI_GREEN:
        ci = facts.get("ci")
        if ci == "green":
            return "pass"
        if ci in ("red", "incomplete"):
            return "fail"
        return "unknown"
    if not facts.get("exists"):
        return "fail"
    if "min_bytes" in spec and facts.get("size", -1) < spec["min_bytes"]:
        return "fail"
    if "sha256" in spec and facts.get("sha256") != spec["sha256"]:
        return "fail"
    if "baseline" in facts:
        baseline = facts["baseline"]
        if not isinstance(baseline, dict):
            return "unknown"
        if baseline.get("exists") is False:
            return "pass"
        if baseline.get("exists") is not True or not baseline.get("sha256"):
            return "unknown"
        if baseline["sha256"] == facts.get("sha256"):
            return "fail"
    return "pass"
