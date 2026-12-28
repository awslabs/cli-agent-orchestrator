"""GitHub observations through the backlog API, using an isolated database."""

import hashlib
import json
import logging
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
    submit,
)
from test.api.test_backlog_agents import configure as configure_agents
from test.api.test_backlog_attempts import clock  # noqa: F401
from test.api.test_backlog_attempts import configure as configure_attempts
from test.api.test_backlog_attempts import feed, observe, rows, tables
from test.api.test_backlog_conductor import cao, conducted, started, task_row  # noqa: F401
from test.api.test_backlog_wakes import configure as configure_wakes
from test.fixtures.backlog_refresh import only_the_tests_own_passes  # noqa: F401
from uuid import uuid4

import pytest

from cli_agent_orchestrator.security import auth
from cli_agent_orchestrator.services import task_service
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
        ("red_shared", ("waiting", "ci_repo_wide", "unknown")),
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


@pytest.mark.parametrize("ci", ["pending", "red_shared"])
def test_person_acceptance_ends_the_ci_wait(isolated, tmp_path, clock, ci):
    _, settings = isolated
    configure(settings)
    either = {"any": [pr_check(kind="ci_green@1"), PERSON]}
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", {"all": [ARTIFACT, either]})
        file(api, clock[0], facts={"prs": [pr(ci=ci)]})
        refresh(api)
        item = show(api, "one")
        assert item["state"] == "waiting"
        accepted = api.post(
            f"{WORKPLACE}/items/{item['item_id']}/accept",
            json={"check_hash": item["check_hash"]},
            headers={"Idempotency-Key": "accept"},
        )
        assert accepted.status_code == 202, accepted.text
        refresh(api)
        assert outcome(api) == ("ready", "eligible", "fail")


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


@pytest.mark.parametrize("other", ["pending", "red", "red_shared"])
def test_ci_under_a_satisfied_any_does_not_hold_a_worker_item(cao, tmp_path, clock, other):
    either = {"any": [pr_check(5, kind="ci_green@1"), pr_check(6, kind="ci_green@1")]}
    with client() as api:
        conducted(api, tmp_path, "work", check={"all": [ARTIFACT, either]})
        file(api, clock[0], facts={"prs": [pr(5, ci="green"), pr(6, ci=other)]})
        refresh(api)
        assert outcome(api, "work") == ("ready", "eligible", "fail")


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


@pytest.mark.parametrize("mode", ["attempts-off", "attempts-on", "agents-on"])
def test_caller_id_refused_with_zero_rows(isolated, tmp_path, clock, mode):
    database, settings = isolated
    if mode == "agents-on":
        configure_agents(settings)
    else:
        configure_attempts(settings, attempts=mode == "attempts-on")
    with client() as api:
        register(api, tmp_path)
        for fields in ({"facts": {}}, {"unchanged_since": clock[0] - 1}):
            for caller_id in ("", "deadbeef"):
                response = api.post(
                    f"{WORKPLACE}/requests",
                    params={"caller_id": caller_id},
                    json=body(clock[0], **fields),
                    headers={"Idempotency-Key": uuid4().hex},
                )
                assert response.status_code == 403, response.text
        assert rows(database, "SELECT * FROM backlog_requests") == []
        assert rows(database, "SELECT * FROM backlog_sources") == []
        assert rows(database, "SELECT * FROM backlog_github_facts") == []


def test_idp_can_read_github_route_but_cannot_file_facts(isolated, tmp_path, clock, monkeypatch):
    database, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
    monkeypatch.setenv("CAO_AUTH_JWKS_URI", "http://test.invalid/jwks")
    monkeypatch.setenv("CAO_AUTH_ISSUER", "https://issuer.invalid")
    monkeypatch.setattr(
        auth,
        "verified_claims",
        lambda token: {
            "iss": "https://issuer.invalid",
            "sub": "test",
            "scope": "cao:read cao:write",
        },
    )
    headers = {"Authorization": "Bearer stub", "Idempotency-Key": "idp"}
    with client() as api:
        for fields in ({"facts": {}}, {"unchanged_since": clock[0] - 1}):
            response = api.post(
                f"{WORKPLACE}/requests", json=body(clock[0], **fields), headers=headers
            )
            assert response.status_code == 403, response.text
        assert api.get(f"{WORKPLACE}/github").status_code == 401
        assert api.get(f"{WORKPLACE}/github", headers=headers).status_code == 200
    assert rows(database, "SELECT * FROM backlog_requests") == []


def read_github(api):
    response = api.get(f"{WORKPLACE}/github")
    assert response.status_code == 200, response.text
    return response.json()


def test_github_route_shows_wanted_stuck_and_record_age_without_writes(isolated, tmp_path, clock):
    database, settings = isolated
    configure(settings)
    original = clock[0]
    with client() as api:
        register(api, tmp_path)
        assert read_github(api) == {"repos": {}, "wanted": {}, "stuck": []}
        add(api, "draft", pr_check(1))
        approved_check(api, "cancelled", pr_check(2))
        submit(api, "cancel", key="cancelled")
        approved_check(api, "done", pr_check(3))
        approved_check(api, "closed", {"all": [pr_check(4), pr_check(4)]})
        approved_check(api, "wrong-base", pr_check(5))
        approved_check(api, "ci-red", pr_check(6, kind="ci_green@1"))
        approved_check(api, "open", pr_check(7))
        approved_check(api, "missing", pr_check(8))
        entries = [
            pr(3, state="merged"),
            pr(4, state="closed"),
            pr(5, state="merged", base="1234567890abcdef"),
            pr(6, state="merged", ci="red"),
            pr(7, state="open"),
        ]
        observed = {"prs": entries, "issues": [issue(7)]}
        file(api, original, facts=observed)
        refresh(api)
        clock[0] += 123
        with migration.connect(database, "read") as connection:
            before = tuple(connection.iterdump())
        assert api.get("/backlog/workplaces/other/github").status_code == 404
        assert read_github(api) == {
            "repos": {
                REPO: {
                    "source_generation": original,
                    "source_health": "healthy",
                    "facts_generation": original,
                    "confirmed_generation": original,
                    "age_ms": 123,
                    "usable": True,
                    "facts": observed,
                }
            },
            "wanted": {REPO: {"prs": [4, 5, 6, 7, 8], "issues": []}},
            "stuck": [
                {"key": "ci-red", "repo": REPO, "pr": 6},
                {"key": "closed", "repo": REPO, "pr": 4},
                {"key": "wrong-base", "repo": REPO, "pr": 5},
            ],
        }
        with migration.connect(database, "read") as connection:
            assert tuple(connection.iterdump()) == before
        clock[0] = original + 3_600_000
        stale = read_github(api)
        assert stale["repos"][REPO]["usable"] is False
        assert stale["repos"][REPO]["age_ms"] == 3_600_000
        assert stale["stuck"] == []
        assert stale["wanted"] == {REPO: {"prs": [4, 5, 6, 7, 8], "issues": []}}


def test_github_fact_canaries_stay_out_of_history_events_and_logs(
    isolated, tmp_path, clock, caplog
):
    database, settings = isolated
    configure(settings)
    caplog.set_level(logging.DEBUG)
    branch_digest = "a44cc156dab89f00"
    head = "62be8b53d35f2aa1904fff5b83817cfb2edf01a2"
    title = "GitHub title canary 9cf730"
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        response = post(api, body(clock[0], facts={"prs": [pr(title=title)]}))
        assert response.status_code == 422, response.text
        receipt = file(api, clock[0], facts={"prs": [pr(base=branch_digest, head=head)]})
        refresh(api)
        assert status(api, receipt)["status"] == "applied"
        assert outcome(api) == ("waiting", "github_pending", "unknown")
        for canary in (branch_digest, head, title):
            assert canary not in response.text
            assert canary not in caplog.text
            for table in ("backlog_history", "cao_events"):
                payloads = rows(database, f"SELECT payload FROM {table}")
                assert payloads
                assert all(canary not in payload for (payload,) in payloads)


def test_flag_off_has_no_github_route_or_table_and_tasks_refuse_kinds(cao, tmp_path):
    database, settings, _ = cao
    configure(settings, backlog=False, tasks=True)
    with client() as api:
        assert api.get(f"{WORKPLACE}/github").status_code == 404
        assert not [
            path for path in api.get("/openapi.json").json()["paths"] if path.startswith("/backlog")
        ]
        for kind in ("pr_merged@1", "ci_green@1"):
            task = task_service.create(
                "work", "result", actor="owner", working_directory=str(tmp_path)
            )
            with pytest.raises(ValueError, match="unsupported check kind"):
                task_service.approve(task["id"], actor="owner", check=pr_check(kind=kind))
    assert not tables(database)


def test_wakes_keep_github_pending_out_and_use_fresh_github_sources(cao, tmp_path, clock):
    _, settings, _ = cao
    configure_wakes(settings, {"mode": "dry_run"})
    with client() as api:
        register(api, tmp_path)
        file(api, clock[0], facts={"prs": [pr()]})
        refresh(api)

        # A confirmed GitHub reading is still fresh after the general source TTL.
        clock[0] += 11 * 60_000
        approved_check(api, "waiting", pr_check())
        approved_check(api, "ready", ARTIFACT, source_key=SOURCE)
        refresh(api)

        assert outcome(api, "waiting") == ("waiting", "github_pending", "unknown")
        assert outcome(api, "ready")[:2] == ("ready", "eligible")
        response = api.get(f"{WORKPLACE}/wakes")
        assert response.status_code == 200, response.text
        assert [item["key"] for wake in response.json()["wakes"] for item in wake["items"]] == [
            "ready"
        ]


def test_same_number_in_another_repository_does_not_complete(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        approved_check(api, "other", pr_check() | {"repo": "owner/other"})
        file(api, clock[0], facts={"prs": [pr(state="merged")]})
        refresh(api)
        assert outcome(api)[0] == "done"
        assert outcome(api, "other") == ("unknown", "source_unavailable", "unknown")


def test_late_and_degraded_renewals(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    start = clock[0]
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        file(api, start, facts={"prs": [pr()]})
        refresh(api)
        clock[0] = start + 3_600_001
        file(api, start + 1, unchanged_since=start)  # read an hour ago, filed now
        refresh(api)
        assert outcome(api)[1] == "source_unavailable"
        file(api, clock[0], unchanged_since=start)
        refresh(api)
        assert outcome(api)[1] == "github_pending"
        clock[0] += 1
        file(api, clock[0], unchanged_since=start, health="degraded")
        refresh(api)
        assert outcome(api)[1] == "source_unavailable"


def test_sixty_second_edges(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    now = clock[0]
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        early = file(api, now + 60_001, facts={})
        clock[0] = now + 1  # the bound uses the time received, not the time applied
        refresh(api)
        assert status(api, early)["reason"] == "stale_generation"
        file(api, now + 60_001, facts={"prs": [pr()]})  # 60,000 ms ahead of now + 1
        refresh(api)
        blocked = file(api, now + 1, facts={})
        refresh(api)
        assert status(api, blocked)["reason"] == "stale_generation"
        clock[0] = now - 59_999  # facts received 60,000 ms ahead of the clock stay usable
        refresh(api)
        assert outcome(api)[1] == "github_pending"
        clock[0] = now + 1 + 3_600_000  # an hour from receipt, not from the generation
        refresh(api)
        assert outcome(api)[1] == "source_unavailable"


def test_blockers_precede_github_pending_for_approved_items(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        for key in ("dep", "parked", "held", "first"):
            approved_check(api, key, pr_check())
        submit(api, "depend", key="dep", dependency_key="first")
        submit(api, "park", key="parked", reason="later")
        submit(api, "hold", key="held", who="user", on="none", ask="q")
        file(api, clock[0], facts={"prs": [pr()]})
        refresh(api)
        assert [outcome(api, k)[1] for k in ("dep", "parked", "held", "first")] == [
            "dependency_pending",
            "parked",
            "active_hold",
            "github_pending",
        ]


def test_ci_on_a_merged_pr_and_replacement_by_an_empty_record(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "green", pr_check(1, kind="ci_green@1"))
        approved_check(api, "unread", pr_check(2, kind="ci_green@1"))
        file(
            api, clock[0], facts={"prs": [pr(1, state="merged", ci="green"), pr(2, state="merged")]}
        )
        refresh(api)
        assert outcome(api, "green")[0] == "done"
        assert read_github(api)["stuck"] == [{"key": "unread", "repo": REPO, "pr": 2}]
        clock[0] += 1
        file(api, clock[0], facts={})
        refresh(api)
        assert read_github(api)["repos"][REPO]["facts"] == {"prs": [], "issues": []}


def test_route_scope_and_unconfirmed_age(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        register(api, tmp_path, "other")
        approved_check(api, "one", pr_check())
        start = clock[0]
        file(api, start, facts={"prs": [pr()]})
        refresh(api)
        clock[0] += 10
        wrong = file(api, clock[0], unchanged_since=start - 1)
        refresh(api)
        assert status(api, wrong)["reason"] == "stale_generation"
        assert read_github(api)["repos"][REPO]["source_generation"] == start
        file(api, clock[0])
        refresh(api)
        record = read_github(api)["repos"][REPO]
        assert (record["usable"], record["age_ms"]) == (False, 10)
        assert api.get("/backlog/workplaces/other/github").json() == {
            "repos": {},
            "wanted": {},
            "stuck": [],
        }


def test_status_counts_reported_and_missing_sources(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "one", source_key="never-reported")
        file(api, clock[0], facts={})
        refresh(api)
        health = api.get("/backlog/status?workplace=demo").json()["source_health"]
        assert health == {"healthy": 1, "degraded": 1}


def test_caller_guard_edges_and_refused_values(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        for data, code in (([1], 422), (body(clock[0]), 202)):
            response = api.post(
                f"{WORKPLACE}/requests",
                params={"caller_id": "x"},
                json=data,
                headers={"Idempotency-Key": "k"},
            )
            assert response.status_code == code, response.text
        bad = {"kind": "add", "key": "bad", "title": "Bad", "check": pr_check(repo="owner/..")}
        assert post(api, bad).status_code == 422
        assert post(api, body(clock[0], facts={"prs": [pr(ci=None)]})).status_code == 422
