"""Closed, versioned completion checks: read facts, evaluate purely, persist elsewhere."""

import hashlib
import json
import os
import stat
from pathlib import Path

MAX_DEPTH = 3
MAX_LEAVES = 16
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
CORE_KINDS = frozenset({"artifact_present@1", "person_accepted@1"})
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


def validate_check(spec: dict, working_directory: str | Path) -> str:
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
        if not isinstance(kind, str) or kind not in CORE_KINDS:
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
        row = conn.execute(
            "SELECT who, channel, trust, created_at FROM task_acceptances WHERE task_id=? AND who=?",
            (task_id, spec["who"]),
        ).fetchone()
        return (
            dict(zip(("who", "channel", "trust", "accepted_at"), row))
            if row
            else {"accepted": False}
        )
    try:
        path = _contained(spec["path"], Path(working_directory))
        if not path.exists():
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
    if not facts.get("exists"):
        return "fail"
    if "min_bytes" in spec and facts.get("size", -1) < spec["min_bytes"]:
        return "fail"
    if "sha256" in spec and facts.get("sha256") != spec["sha256"]:
        return "fail"
    return "pass"
