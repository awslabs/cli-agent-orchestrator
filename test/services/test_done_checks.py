"""Closed, deterministic, fail-closed completion checks."""

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

from cli_agent_orchestrator.services.done_checks import (
    canonical_hash,
    evaluate_facts,
    read_facts,
    validate_check,
)
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

ARTIFACT = {"kind": "artifact_present@1", "path": "result.txt", "min_bytes": 2}


@pytest.mark.parametrize("kind", [[], {}])
def test_unhashable_check_kind_is_rejected_as_invalid(tmp_path, kind):
    with pytest.raises(ValueError, match="unsupported check kind"):
        validate_check({"kind": kind}, tmp_path)


@pytest.mark.parametrize("path", ["../escape.txt", "nested/../../escape.txt"])
def test_artifact_rejects_parent_traversal(tmp_path, path):
    with pytest.raises(ValueError, match="escapes"):
        validate_check({"kind": "artifact_present@1", "path": path}, tmp_path)


def test_artifact_rejects_symlink_outside_workdir(tmp_path):
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("not task evidence")
    (tmp_path / "link.txt").symlink_to(outside)
    with pytest.raises(ValueError, match="escapes"):
        validate_check({"kind": "artifact_present@1", "path": "link.txt"}, tmp_path)


@pytest.mark.parametrize("facts", [None, {"exists": False}, {"exists": True, "size": 1}])
def test_unknown_never_passes_even_inside_any(tmp_path, facts):
    check = {"any": [ARTIFACT, ARTIFACT]}
    assert evaluate_facts(check, [facts, facts]) != "pass"
    if facts is None:
        assert evaluate_facts(check, [facts, facts]) == "unknown"


@pytest.mark.parametrize(
    "left,right,all_result,any_result",
    [
        ("pass", "pass", "pass", "pass"),
        ("pass", "fail", "fail", "pass"),
        ("pass", "unknown", "unknown", "pass"),
        ("fail", "pass", "fail", "pass"),
        ("fail", "fail", "fail", "fail"),
        ("fail", "unknown", "fail", "unknown"),
        ("unknown", "pass", "unknown", "pass"),
        ("unknown", "fail", "fail", "unknown"),
        ("unknown", "unknown", "unknown", "unknown"),
    ],
)
def test_all_and_any_have_explicit_three_valued_truth_tables(left, right, all_result, any_result):
    facts = {"pass": {"exists": True, "size": 3}, "fail": {"exists": False}, "unknown": None}
    for operator, expected in (("all", all_result), ("any", any_result)):
        assert (
            evaluate_facts({operator: [ARTIFACT, ARTIFACT]}, [facts[left], facts[right]])
            == expected
        )


def test_reader_failure_is_unknown_and_never_satisfies_check(tmp_path, monkeypatch):
    (tmp_path / "result.txt").write_text("ready")
    original_open = os.open

    def unreadable(path, *args, **kwargs):
        if Path(path).name == "result.txt":
            raise OSError("unreadable artifact")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", unreadable)
    with closing_transaction(sqlite3.connect(":memory:")) as connection:
        facts = read_facts(ARTIFACT, tmp_path, connection, "task-id")
    assert facts is None
    assert evaluate_facts(ARTIFACT, facts) == "unknown"


def test_oversized_artifact_is_unknown_without_hashing_file(tmp_path):
    from cli_agent_orchestrator.services import done_checks

    with (tmp_path / "result.txt").open("wb") as artifact:
        artifact.seek(64 * 1024 * 1024)
        artifact.write(b"x")
    with closing_transaction(sqlite3.connect(":memory:")) as connection:
        facts = read_facts(ARTIFACT, tmp_path, connection, "task-id")
    assert facts is None
    assert evaluate_facts(ARTIFACT, facts) == "unknown"
    assert done_checks.MAX_ARTIFACT_BYTES == 64 * 1024 * 1024


def test_result_and_hash_are_deterministic_over_fixed_facts(tmp_path):
    first = {"all": [ARTIFACT, {"any": [ARTIFACT, ARTIFACT]}]}
    reordered = {
        "all": [
            {"min_bytes": 2, "path": "result.txt", "kind": "artifact_present@1"},
            {"any": [ARTIFACT, ARTIFACT]},
        ]
    }
    facts = [{"exists": True, "size": 5}, [{"exists": False}, {"exists": True, "size": 5}]]
    expected_hash = hashlib.sha256(
        b'{"all":[{"kind":"artifact_present@1","min_bytes":2,"path":"result.txt"},{"any":[{"kind":"artifact_present@1","min_bytes":2,"path":"result.txt"},{"kind":"artifact_present@1","min_bytes":2,"path":"result.txt"}]}]}'
    ).hexdigest()
    for _ in range(3):
        assert validate_check(first, tmp_path) == expected_hash
        assert canonical_hash(reordered) == expected_hash
        assert evaluate_facts(first, facts) == "pass"
        assert evaluate_facts(reordered, facts) == "pass"


def test_same_facts_twice_give_identical_result_and_hash(tmp_path):
    spec = {"all": [ARTIFACT, {"any": [ARTIFACT, ARTIFACT]}]}
    facts = [{"exists": True, "size": 5}, [{"exists": False}, {"exists": True, "size": 5}]]
    first = evaluate_facts(spec, facts), validate_check(spec, tmp_path)
    second = evaluate_facts(spec, facts), validate_check(spec, tmp_path)
    assert first == second == ("pass", canonical_hash(spec))


def test_person_acceptance_facts_require_cli_channel():
    spec = {"kind": "person_accepted@1", "who": "owner", "ask": "Accept result?"}
    assert evaluate_facts(spec, {"who": "owner", "channel": "api"}) != "pass"
    assert evaluate_facts(spec, {"who": "owner", "channel": "mcp"}) != "pass"
    assert evaluate_facts(spec, {"who": "owner", "channel": "cli"}) == "pass"
