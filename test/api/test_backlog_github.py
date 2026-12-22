"""GitHub observations through the backlog API, using an isolated database."""

import hashlib
import json
import sqlite3
from test.api.test_backlog import (  # noqa: F401
    ARTIFACT,
    PERSON,
    WORKPLACE,
    add,
    approval,
    client,
    configure,
    isolated,
    refresh,
    register,
    show,
    status,
)
from test.api.test_backlog_attempts import clock  # noqa: F401
from test.api.test_backlog_attempts import configure as configure_attempts
from test.api.test_backlog_attempts import feed, observe, rows, tables
from test.api.test_backlog_conductor import cao, conducted, started, task_row  # noqa: F401
from uuid import uuid4

import pytest

from cli_agent_orchestrator.services.backlog import migration, store

REPO = "owner/repo"
SOURCE = f"github:{REPO}"
MAX_INT = 2**63 - 1
BASE = "0d6e4079e36703eb"  # SHA-256 prefix of main
HEAD = "0123456789abcdef0123456789abcdef01234567"


def pr(number=5, **fields):
    return {"pr": number, "state": "open", "base": BASE, "head": HEAD, **fields}


def issue(number=5, **fields):
    return {"issue": number, "state": "open", **fields}


def body(generation, *, source=SOURCE, health="healthy", **fields):
    return {
        "kind": "observe_source",
        "source_key": source,
        "source_generation": generation,
        "source_health": health,
        **fields,
    }


def post(api, observation, *, path=WORKPLACE, key=None):
    return api.post(
        f"{path}/requests",
        json=observation,
        headers={"Idempotency-Key": key or uuid4().hex},
    )


def file(api, generation, *, path=WORKPLACE, **fields):
    response = post(api, body(generation, **fields), path=path)
    assert response.status_code == 202, response.text
    return response.json()


def test_generation_order_and_future_boundary(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    now = clock[0]
    with client() as api:
        register(api, tmp_path)
        initial = file(api, now, facts={})
        lower = file(api, now - 1, facts={})
        equal = file(api, now, facts={})
        too_far = file(api, now + 60_001, facts={})
        boundary = file(api, now + 60_000, facts={})
        refresh(api)
        for receipt in (initial, boundary):
            assert status(api, receipt)["status"] == "applied"
        for receipt in (lower, equal, too_far):
            outcome = status(api, receipt)
            assert (outcome["status"], outcome["reason"]) == ("rejected", "stale_generation")


def test_plain_github_counter_cannot_block_honest_record(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        github = feed(api, MAX_INT, source=SOURCE)
        other = feed(api, MAX_INT)
        honest = file(api, clock[0], facts={})
        refresh(api)
        assert status(api, github)["reason"] == "stale_generation"
        assert status(api, other)["status"] == "applied"
        assert status(api, honest)["status"] == "applied"


def test_confirmation_must_name_the_original_facts_generation(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    now = clock[0]
    with client() as api:
        register(api, tmp_path)
        record = file(api, now - 10, facts={"prs": [pr()]})
        renewal = file(api, now - 9, unchanged_since=now - 10)
        wrong = file(api, now - 8, unchanged_since=now - 9)
        repeated = file(api, now - 7, unchanged_since=now - 10)
        refresh(api)
        for receipt in (record, renewal, repeated):
            assert status(api, receipt)["status"] == "applied"
        assert status(api, wrong)["reason"] == "stale_generation"


@pytest.mark.parametrize(
    "overrides",
    [
        {"source_key": "github:Owner/repo"},
        {"source_key": "github:owner/long/repo"},
        {"source_key": "github:.owner/repo"},
        {"source_key": "github:owner/."},
        {"source_key": "github:" + "a" * 109 + "/r"},
        {"source_key": "other:owner/repo"},
        {"facts": {"prs": [pr(number) for number in range(1, 82)]}},
        {"facts": {"issues": [issue(number) for number in range(1, 42)]}},
        {"facts": {"prs": [pr(), pr()]}},
        {"facts": {"issues": [issue(), issue()]}},
        {"facts": {"prs": [pr(title="title canary")]}},
        {"facts": {"main": {}}},
        {"facts": {"prs": [pr("5")]}},
        {"facts": {"prs": [pr(0)]}},
        {"facts": {"issues": [issue(10_000_000)]}},
        {"facts": {"prs": [pr(base=BASE.upper())]}},
        {"facts": {"prs": [pr(head=HEAD[:-1])]}},
        {"facts": {"prs": [pr(review_at=-1)]}},
        {"source_health": "degraded"},
        {"unchanged_since": 1},
    ],
)
def test_invalid_facts_are_refused(isolated, tmp_path, clock, overrides):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        observation = body(clock[0], facts={}) | overrides
        response = post(api, observation)
        assert response.status_code == 422, response.text


def test_pr_and_issue_can_share_a_number_and_replay_is_idempotent(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        observation = body(clock[0], facts={"prs": [pr()], "issues": [issue()]})
        first = post(api, observation, key="record")
        assert first.status_code == 202, first.text
        refresh(api)
        applied = status(api, first.json())
        assert applied["status"] == "applied"
        replay = post(api, observation, key="record")
        assert replay.status_code == 200
        assert replay.json() == applied
        changed = post(api, observation | {"facts": {"prs": [pr()]}}, key="record")
        assert changed.status_code == 409


def test_max_record_and_wire_size_boundary(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        facts = {
            "prs": [
                pr(number, state="closed", ci="red_shared", review_at=MAX_INT, comment_at=MAX_INT)
                for number in range(9_999_920, 10_000_000)
            ],
            "issues": [
                issue(number, state="closed", comment_at=MAX_INT)
                for number in range(9_999_960, 10_000_000)
            ],
        }
        source = "github:" + "a" * 108 + "/b"
        compact = json.dumps(body(clock[0], source=source, facts=facts), separators=(",", ":"))
        assert len(compact) < 32_768
        padded = json.dumps(body(clock[0] + 1, source=source, facts=facts))
        for key, content, code in (
            ("compact", compact, 202),
            ("boundary", padded.ljust(32_768), 202),
            ("too-large", padded.ljust(32_769), 413),
        ):
            response = api.post(
                f"{WORKPLACE}/requests",
                content=content,
                headers={"Idempotency-Key": key},
            )
            assert response.status_code == code, response.text
            if code == 202:
                refresh(api)
                assert status(api, response.json())["status"] == "applied"


def test_clock_correction_allows_a_new_generation(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    now = clock[0]
    with client() as api:
        register(api, tmp_path)
        clock[0] += 86_400_000
        future = feed(api, clock[0], source=SOURCE)
        refresh(api)
        assert status(api, future)["status"] == "applied"
        clock[0] = now
        honest = feed(api, now, source=SOURCE)
        refresh(api)
        assert status(api, honest)["status"] == "applied"


def test_fact_ttl_is_shared_by_status_items_and_external_attempts(isolated, tmp_path, clock):
    _, settings = isolated
    configure_attempts(settings, ttl=7200)
    generation = clock[0]
    with client() as api:
        register(api, tmp_path)
        add(api, "own-source", source_key=SOURCE)
        approval(api, "own-source")
        add(api, "external")
        approval(api, "external")
        receipt = file(api, generation, facts={"prs": [pr()]})
        opened = observe(api, key="external", source=SOURCE, generation=generation)
        refresh(api)
        assert status(api, receipt)["status"] == "applied"
        assert status(api, opened)["status"] == "applied"
        for age in (11 * 60_000, 59 * 60_000):
            clock[0] = generation + age
            refresh(api)
            assert api.get("/backlog/status?workplace=demo").json()["source_health"] == {
                "healthy": 1
            }
            assert show(api, "own-source")["state"] == "ready"
            assert show(api, "external")["attempt"]["status"] == "active"

        clock[0] = generation + 3_600_000
        refresh(api)
        assert api.get("/backlog/status?workplace=demo").json()["source_health"] == {"degraded": 1}
        assert show(api, "own-source")["rule"] == "source_unavailable"
        attempt = show(api, "external")["attempt"]
        assert (attempt["status"], attempt["status_reason"]) == ("stale", "source_unavailable")


def test_migrate_existing_schema_twice_then_enable_attempts(isolated, tmp_path):
    database, settings = isolated
    configure(settings)
    with migration.connect(database, "write") as connection:
        for statement in migration.DDL:
            if "backlog_github_facts" not in statement:
                connection.execute(statement)
        connection.execute("INSERT INTO backlog_schema VALUES (1,1)")
    with client() as api:
        register(api, tmp_path)
    for _ in range(2):
        migration.migrate(database)
    assert "backlog_github_facts" in tables(database)
    assert "backlog_component_schema" not in tables(database)
    configure_attempts(settings)
    with client() as api:
        assert api.get("/backlog/status").json()["attempts"] == "effective"
    assert "backlog_component_schema" in tables(database)
    assert rows(database, "SELECT version FROM backlog_schema") == [(1,)]


def test_migration_refuses_incompatible_fact_table(isolated):
    database, _ = isolated
    with migration.connect(database, "write") as connection:
        connection.execute("CREATE TABLE backlog_github_facts (facts TEXT)")
    with pytest.raises(sqlite3.DatabaseError, match="incompatible backlog schema"):
        migration.migrate(database)


def test_facts_persist_and_are_scoped_by_workplace(isolated, tmp_path, clock):
    database, settings = isolated
    configure(settings)
    initial = clock[0]
    with client() as api:
        register(api, tmp_path)
        register(api, tmp_path, "other")
        file(api, initial, facts={"prs": [pr(1)]})
        file(api, initial, path="/backlog/workplaces/other", facts={"prs": [pr(2)]})
        refresh(api)
        assert api.post("/backlog/workplaces/other/refresh").status_code == 200
    with client() as api:
        clock[0] += 1
        renewed = file(api, clock[0], unchanged_since=initial)
        refresh(api)
        assert status(api, renewed)["status"] == "applied"
    with migration.connect(database, "read") as connection:
        for slug, pr_number, confirmed_at in (("demo", 1, initial + 1), ("other", 2, initial)):
            source = store.snapshot(connection, slug).sources[SOURCE]
            assert source.github is not None
            assert source.github.facts_generation == initial
            assert source.github.confirmed_generation == confirmed_at
            assert [entry.pr for entry in source.github.facts.prs] == [pr_number]


def pr_check(number=5, *, kind="pr_merged@1", **fields):
    return {"kind": kind, "repo": REPO, "pr": number, **fields}


def approved_check(api, key, check, **fields):
    add(api, key, check, **fields)
    approval(api, key)


def outcome(api, key="one"):
    item = show(api, key)
    return item["state"], item["rule"], item["check_result"]


def test_merged_fact_completes_in_same_refresh_and_latches(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        refresh(api)
        assert outcome(api) == ("unknown", "source_unavailable", "unknown")
        receipt = file(api, clock[0], facts={"prs": [pr(state="merged")]})
        projected = refresh(api)
        applied = status(api, receipt)
        assert applied["status"] == "applied"
        assert outcome(api) == ("done", "check_passed", "pass")
        assert show(api, "one")["done_at"] == applied["applied_at"] == projected["computed_at"]
        clock[0] += 1
        file(api, clock[0], facts={"prs": [pr()]})
        refresh(api)
        assert outcome(api) == ("done", "check_passed", "pass")


def test_open_wrong_base_and_closed_prs_wait(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    release = hashlib.sha256(b"release").hexdigest()[:16]
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        approved_check(api, "branch", pr_check(base="release"))
        for entry, result in (
            (pr(), "unknown"),
            (pr(state="merged", base=release), "fail"),
            (pr(state="closed"), "fail"),
        ):
            clock[0] += 1
            file(api, clock[0], facts={"prs": [entry]})
            refresh(api)
            assert outcome(api) == ("waiting", "github_pending", result)
            item = show(api, "one")
            assert item["blockers"] == ["github_pending"]
            assert item["ready_since"] is None
        assert outcome(api, "branch") == ("done", "check_passed", "pass")


def test_each_ci_value_and_absent(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    entries = (
        ("green", ("done", "check_passed", "pass")),
        ("red", ("waiting", "github_pending", "fail")),
        ("red_shared", ("waiting", "github_pending", "unknown")),
        ("pending", ("waiting", "github_pending", "unknown")),
        ("incomplete", ("waiting", "github_pending", "fail")),
        (None, ("unknown", "source_unavailable", "unknown")),
    )
    with client() as api:
        register(api, tmp_path)
        facts = []
        for number, (value, _) in enumerate(entries, 1):
            approved_check(api, f"ci-{number}", pr_check(number, kind="ci_green@1"))
            facts.append(pr(number, **({"ci": value} if value is not None else {})))
        file(api, clock[0], facts={"prs": facts})
        refresh(api)
        for number, (_, expected) in enumerate(entries, 1):
            assert outcome(api, f"ci-{number}") == expected


def test_missing_degraded_and_unconfirmed_pr_facts(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        refresh(api)
        assert outcome(api) == ("unknown", "source_unavailable", "unknown")
        for fields in (
            {"facts": {"prs": [pr(6)]}},
            {"facts": {"prs": [pr()]}},
            {"health": "degraded"},
            {"facts": {"prs": [pr()]}},
            {},
        ):
            clock[0] += 1
            receipt = file(api, clock[0], **fields)
            refresh(api)
            assert status(api, receipt)["status"] == "applied"
            if fields == {"facts": {"prs": [pr()]}}:
                assert outcome(api) == ("waiting", "github_pending", "unknown")
            else:
                assert outcome(api) == ("unknown", "source_unavailable", "unknown")


def test_age_is_read_time_and_ttls_have_exact_boundaries(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    now = clock[0]
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        approved_check(api, "plain", ARTIFACT, source_key="feed")
        file(api, now - 3_599_999, facts={"prs": [pr()]})
        feed(api, 1)
        refresh(api)
        assert outcome(api) == ("waiting", "github_pending", "unknown")
        clock[0] = now + 1
        refresh(api)
        assert outcome(api) == ("unknown", "source_unavailable", "unknown")
        clock[0] = now + 599_999
        refresh(api)
        assert show(api, "plain")["state"] == "ready"
        clock[0] = now + 600_000
        refresh(api)
        assert show(api, "plain")["rule"] == "source_unavailable"


def test_clock_rollback_immediately_hides_future_facts(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    now = clock[0]
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        clock[0] = now + 86_400_000
        file(api, clock[0], facts={"prs": [pr()]})
        refresh(api)
        assert outcome(api) == ("waiting", "github_pending", "unknown")
        clock[0] = now
        refresh(api)
        assert outcome(api) == ("unknown", "source_unavailable", "unknown")
        receipt = file(api, now, facts={"prs": [pr(state="merged")]})
        refresh(api)
        assert status(api, receipt)["status"] == "applied"
        assert outcome(api) == ("done", "check_passed", "pass")


def test_renewal_extends_age_but_wrong_generation_does_not(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    initial = clock[0]
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        file(api, initial, facts={"prs": [pr()]})
        refresh(api)
        clock[0] = initial + 3_600_000
        file(api, clock[0], unchanged_since=initial)
        refresh(api)
        assert outcome(api) == ("waiting", "github_pending", "unknown")
        clock[0] += 3_600_000
        bad = file(api, clock[0], unchanged_since=initial + 3_600_000)
        refresh(api)
        assert status(api, bad)["reason"] == "stale_generation"
        assert outcome(api) == ("unknown", "source_unavailable", "unknown")


def test_person_fallback_and_person_after_merge(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "either", {"any": [pr_check(), PERSON]})
        approved_check(api, "both", {"all": [pr_check(), PERSON]})
        file(api, clock[0], facts={"prs": [pr()]})
        refresh(api)
        either = show(api, "either")
        accepted = api.post(
            f"{WORKPLACE}/items/{either['item_id']}/accept",
            json={"check_hash": either["check_hash"]},
            headers={"Idempotency-Key": "accept-either"},
        )
        assert accepted.status_code == 202, accepted.text
        refresh(api)
        assert outcome(api, "either") == ("done", "check_passed", "pass")
        assert outcome(api, "both") == ("waiting", "github_pending", "fail")
        clock[0] += 1
        file(api, clock[0], facts={"prs": [pr(state="merged")]})
        refresh(api)
        assert outcome(api, "both") == ("ready", "eligible", "fail")


def test_live_attempt_precedes_github_pending(isolated, tmp_path, clock):
    _, settings = isolated
    configure_attempts(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        file(api, clock[0], facts={"prs": [pr()]})
        feed(api, 1)
        opened = observe(api)
        refresh(api)
        assert status(api, opened)["status"] == "applied"
        assert outcome(api) == ("working", "attempt_external", "unknown")


def test_fix_ci_can_complete_without_report_or_start_with_report_only(cao, tmp_path, clock):
    database, _, _ = cao
    ci = pr_check(kind="ci_green@1")
    check = {"any": [ci, {"all": [ARTIFACT, ci]}]}
    with client() as api:
        conducted(api, tmp_path, "work", "green", check=check)
        file(api, clock[0], facts={"prs": [pr(ci="red")]})
        refresh(api)
        assert outcome(api, "work") == ("ready", "eligible", "fail")
        started_attempt = started(api, "work")
        task = task_row(database, started_attempt["task_id"])
        assert json.loads(task["done_check"]) == ARTIFACT
        clock[0] += 1
        file(api, clock[0], facts={"prs": [pr(ci="green")]})
        refresh(api)
        assert not (tmp_path / ARTIFACT["path"]).exists()
        assert outcome(api, "green") == ("done", "check_passed", "pass")
        assert outcome(api, "work") == ("done", "check_passed", "pass")


@pytest.mark.parametrize(
    "check",
    [
        pr_check(repo="Owner/repo"),
        pr_check(number=True),
        pr_check(base="-main"),
        pr_check(kind="ci_green@1", base="main"),
        pr_check(title="not part of the check"),
    ],
)
def test_invalid_github_leaves_are_rejected(isolated, tmp_path, check):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        response = post(api, {"kind": "add", "key": "bad", "title": "Bad", "check": check})
        assert response.status_code == 422, response.text
