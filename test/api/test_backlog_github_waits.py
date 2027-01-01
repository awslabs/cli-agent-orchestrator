"""GitHub wait references and CI scheduling through the backlog API."""

from test.api.test_backlog import (  # noqa: F401
    ARTIFACT,
    WORKPLACE,
    add,
    client,
    configure,
    isolated,
    refresh,
    register,
    show,
    status,
    submit,
)
from test.api.test_backlog_attempts import clock  # noqa: F401
from test.api.test_backlog_attempts import configure as configure_attempts
from test.api.test_backlog_attempts import feed, observe, rows
from test.api.test_backlog_conductor import cao  # noqa: F401
from test.api.test_backlog_github import (
    REPO,
    approved_check,
    file,
    issue,
    outcome,
    post,
    pr,
    pr_check,
    read_github,
)
from test.api.test_backlog_wakes import configure as configure_wakes

import pytest

from cli_agent_orchestrator.services.backlog.migration import connect
from cli_agent_orchestrator.services.backlog.models import GITHUB_CLOCK_SKEW_MS
from cli_agent_orchestrator.services.backlog.refresh import RefreshLoop
from cli_agent_orchestrator.services.done_checks import _validate_github

DAY = 86_400_000


@pytest.fixture(autouse=True)
def manual_refresh(monkeypatch):
    async def idle(self):
        pass

    monkeypatch.setattr(RefreshLoop, "run", idle)


def hold(api, ref, key="one", who="operator", **fields):
    return submit(api, "hold", key=key, who=who, on=ref, ask="Waiting", **fields)


def active_hold(api, key="one"):
    return show(api, key)["holds"][0]


@pytest.mark.parametrize(
    ("kind", "event", "state"),
    [
        ("pr", "merged", "merged"),
        ("pr", "merged", "closed"),
        ("pr", "review", "open"),
        ("pr", "comment", "open"),
        ("issue", "closed", "closed"),
        ("issue", "comment", "open"),
    ],
)
def test_wait_clears_from_a_fresh_fact_and_stays_closed(
    isolated, tmp_path, clock, kind, event, state
):
    database, settings = isolated
    configure(settings)
    collection, entry = ("prs", pr) if kind == "pr" else ("issues", issue)
    ref = f"{kind}:{REPO}:5:{event}"
    filed_at = clock[0]
    timed = event in {"comment", "review"}
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", ARTIFACT)
        receipt = hold(api, ref)
        if timed:
            file(api, filed_at, facts={collection: [entry(**{f"{event}_at": filed_at})]})
        clock[0] += 100
        refresh(api)
        assert status(api, receipt)["status"] == "applied"
        assert active_hold(api)["ref"] == ref
        assert outcome(api)[1] == "active_hold"

        clock[0] += 1
        evidence = {f"{event}_at": filed_at + 1} if timed else {"state": state}
        file(api, clock[0], facts={collection: [entry(**evidence)]})
        refresh(api)
        assert outcome(api)[:2] == ("ready", "eligible")
        assert rows(database, "SELECT closed_at FROM backlog_holds") == [(clock[0],)]

    with client() as api:
        for facts in ({collection: [entry()]}, {}):
            clock[0] += 1
            file(api, clock[0], facts=facts)
            refresh(api)
            assert show(api, "one")["holds"] == []
            assert outcome(api)[:2] == ("ready", "eligible")


@pytest.mark.parametrize(
    ("kind", "event", "state"),
    [("pr", "merged", "closed"), ("pr", "merged", "merged"), ("issue", "closed", "closed")],
)
def test_terminal_reading_older_than_hold_does_not_clear_it(
    isolated, tmp_path, clock, kind, event, state
):
    _, settings = isolated
    configure(settings)
    collection, entry = ("prs", pr) if kind == "pr" else ("issues", issue)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", ARTIFACT)
        file(api, clock[0], facts={collection: [entry(state=state)]})
        refresh(api)
        clock[0] += 1
        hold(api, f"{kind}:{REPO}:5:{event}")
        refresh(api)
        assert outcome(api)[1] == "active_hold"
        clock[0] += 1
        file(api, clock[0], facts={collection: [entry()]})
        refresh(api)
        assert outcome(api)[1] == "active_hold"


def test_terminal_reading_confirmed_at_filing_can_clear_hold(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", ARTIFACT)
        generation = clock[0]
        file(api, generation, facts={"prs": [pr(state="closed")]})
        refresh(api)
        clock[0] += 1
        hold(api, f"pr:{REPO}:5:merged")
        file(api, clock[0], unchanged_since=generation)
        clock[0] += 1
        refresh(api)
        assert outcome(api)[:2] == ("ready", "eligible")


@pytest.mark.parametrize(
    ("kind", "event"), [("pr", "review"), ("pr", "comment"), ("issue", "comment")]
)
def test_future_answer_clears_only_after_its_time_arrives(isolated, tmp_path, clock, kind, event):
    _, settings = isolated
    configure(settings)
    collection, entry = ("prs", pr) if kind == "pr" else ("issues", issue)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", ARTIFACT)
        hold(api, f"{kind}:{REPO}:5:{event}")
        clock[0] += 1
        file(api, clock[0], facts={collection: [entry(**{f"{event}_at": clock[0] + 1})]})
        refresh(api)
        assert outcome(api)[1] == "active_hold"
        clock[0] += 1
        refresh(api)
        assert outcome(api)[:2] == ("ready", "eligible")


def test_answer_beyond_first_reading_window_can_clear_after_confirmation(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", ARTIFACT)
        hold(api, f"pr:{REPO}:5:comment")
        clock[0] += 1
        generation = clock[0]
        future = generation + GITHUB_CLOCK_SKEW_MS + 1
        reading = {"prs": [pr(comment_at=future)]}
        file(api, generation, facts=reading)
        refresh(api)
        clock[0] = future
        refresh(api)
        assert outcome(api)[1] == "active_hold"
        file(api, generation + 1, unchanged_since=generation)
        refresh(api)
        assert outcome(api)[:2] == ("ready", "eligible")


def test_late_comment_from_slow_read_clears_on_unchanged_confirmation(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", ARTIFACT)
        hold(api, f"pr:{REPO}:5:comment")
        clock[0] += 1
        reading_started_at = clock[0]
        comment_at = reading_started_at + 90_000
        clock[0] = comment_at + 5_000
        file(api, reading_started_at, facts={"prs": [pr(comment_at=comment_at)]})
        refresh(api)
        assert outcome(api)[1] == "active_hold"
        clock[0] += 5_000
        confirmation = file(api, clock[0], unchanged_since=reading_started_at)
        refresh(api)
        assert status(api, confirmation)["status"] == "applied"
        assert outcome(api)[:2] == ("ready", "eligible")


@pytest.mark.parametrize("existing_hold", [True, False], ids=["read", "write"])
def test_hold_refresh_with_extra_database_column(isolated, tmp_path, existing_hold):
    database, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", ARTIFACT)
        ref = f"pr:{REPO}:5:merged"
        if existing_hold:
            receipt = hold(api, ref)
        refresh(api)
        with connect(database, "write") as connection:
            connection.execute("ALTER TABLE backlog_holds ADD COLUMN later_value TEXT")
        if not existing_hold:
            receipt = hold(api, ref)
        refresh(api)
        assert active_hold(api)["ref"] == ref
        assert status(api, receipt)["status"] == "applied"


def test_waits_use_the_right_number_kind_repo_and_confirmed_record(isolated, tmp_path, clock):
    database, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        for key in ("pull", "issue", "missing", "cancelled"):
            approved_check(api, key, ARTIFACT)
        add(api, "draft")
        hold(api, f"pr:{REPO}:5:comment", "pull")
        hold(api, f"issue:{REPO}:5:comment", "issue")
        hold(api, f"issue:{REPO}:8:closed", "missing")
        hold(api, f"issue:{REPO}:9:closed", "draft")
        hold(api, f"pr:{REPO}:10:merged", "cancelled")
        submit(api, "cancel", key="cancelled")
        approved_check(api, "check", pr_check(11))
        refresh(api)
        requests = rows(database, "SELECT COUNT(*) FROM backlog_requests")
        assert read_github(api)["wanted"] == {REPO: {"prs": [5, 11], "issues": [5, 8]}}
        assert rows(database, "SELECT COUNT(*) FROM backlog_requests") == requests
        closed = {"issues": [issue(8, state="closed")]}
        for age, fields in (
            (0, {"source": "github:owner/other", "facts": closed}),
            (3_600_000, {"facts": closed}),
            (0, {}),
            (0, {"health": "degraded"}),
        ):
            clock[0] += age + 1
            generation = clock[0] - age
            file(api, generation, **fields)
            refresh(api)
            assert outcome(api, "missing")[1] == "active_hold"
        clock[0] += 1
        file(api, clock[0], facts={"issues": [issue(comment_at=clock[0])]})
        refresh(api)
        assert outcome(api, "issue")[0] == "ready"
        assert outcome(api, "pull")[1] == "active_hold"
        assert read_github(api)["wanted"] == {REPO: {"prs": [5, 11], "issues": [8]}}
        hold(api, f"issue:{REPO}:5:comment", "issue")
        clock[0] += 1
        file(api, clock[0], facts={"prs": [pr(comment_at=clock[0])]})
        refresh(api)
        assert outcome(api, "pull")[0] == "ready"
        assert outcome(api, "issue")[1] == "active_hold"
        assert outcome(api, "missing")[1] == "active_hold"


def test_wait_returns_and_ordinary_hold_output(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    initial = clock[0]
    with client() as api:
        register(api, tmp_path)
        for key in ("default", "short", "user", "ordinary"):
            approved_check(api, key, ARTIFACT)
        default = hold(api, f"pr:{REPO}:5:merged", "default")
        short = hold(api, f"pr:{REPO}:6:merged", "short", return_days=1)
        hold(api, f"pr:{REPO}:7:merged", "user", who="user", return_days=1)
        hold(api, "none", "ordinary")
        refresh(api)
        assert "ref" not in active_hold(api, "ordinary")
        for age, ready in ((DAY - 1, set()), (DAY, {"short"}), (7 * DAY, {"default", "short"})):
            clock[0] = initial + age
            refresh(api)
            actual = {
                key for key in ("default", "short", "user") if outcome(api, key)[0] == "ready"
            }
            assert actual == ready
        assert show(api, "default")["recheck_hold_id"] == default["request_id"]
        assert show(api, "short")["recheck_hold_id"] == short["request_id"]
        assert read_github(api)["wanted"] == {REPO: {"prs": [7], "issues": []}}


@pytest.mark.parametrize(
    ("ref", "who"),
    [
        (f"pr:{REPO}:5:review", "user"),
        (f"pr:{REPO}:5:comment", "user"),
        (f"issue:{REPO}:5:comment", "user"),
        (f"issue:{REPO}:5:merged", "operator"),
        (f"pr:{REPO}:5:closed", "operator"),
        (f"pr:{REPO}:05:merged", "operator"),
        ("pr:Owner/repo:5:merged", "operator"),
        ("pr:owner/repo:10000000:merged", "operator"),
    ],
)
def test_invalid_wait_references(isolated, tmp_path, ref, who):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        response = post(
            api, {"kind": "hold", "key": "one", "who": who, "on": ref, "ask": "Waiting"}
        )
        assert response.status_code == 422, response.text


def test_longest_issue_reference_is_accepted(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", ARTIFACT)
        ref = "issue:" + "a" * 108 + "/r:9999999:comment"
        receipt = hold(api, ref)
        refresh(api)
        assert status(api, receipt)["status"] == "applied"
        assert active_hold(api)["ref"] == ref


def fix_ci(number=5):
    ci = pr_check(number, kind="ci_green@1")
    return {"any": [ci, {"all": [ARTIFACT, ci]}]}


def test_fix_ci_rules_block_wakes_and_ready_episodes(cao, tmp_path, clock):
    _, settings, _ = cao
    configure_wakes(settings, {"mode": "dry_run", "max_items": 10})
    cases = [
        ("green", "open", "done", "check_passed"),
        ("red", "open", "ready", "eligible"),
        ("red_shared", "open", "waiting", "ci_repo_wide"),
        ("pending", "open", "waiting", "github_pending"),
        ("incomplete", "open", "ready", "eligible"),
        ("red", "merged", "waiting", "github_pending"),
        ("red", "closed", "waiting", "github_pending"),
        (None, "open", "unknown", "source_unavailable"),
    ]
    with client() as api:
        register(api, tmp_path)
        readings = []
        for number, (ci, state, _, _) in enumerate(cases, 1):
            approved_check(api, f"ci-{number}", fix_ci(number))
            readings.append(pr(number, state=state, **({"ci": ci} if ci is not None else {})))
        file(api, clock[0], facts={"prs": readings})
        refresh(api)
        for number, (_, _, state, rule) in enumerate(cases, 1):
            item = show(api, f"ci-{number}")
            assert (item["state"], item["rule"]) == (state, rule)
            if state == "waiting":
                assert item["blockers"] == [rule]
                assert item["ready_since"] is None
        response = api.get(f"{WORKPLACE}/wakes")
        assert response.status_code == 200, response.text
        assert {i["key"] for wake in response.json()["wakes"] for i in wake["items"]} == {
            "ci-2",
            "ci-5",
            # They ended with a failed check, so nobody else has the next step.
            "ci-6",
            "ci-7",
        }
        clock[0] += 1
        readings[2] = pr(3, ci="red")
        file(api, clock[0], facts={"prs": readings})
        refresh(api)
        shared = show(api, "ci-3")
        assert (shared["state"], shared["ready_since"]) == ("ready", clock[0])


@pytest.mark.parametrize(
    ("other_ci", "expected"), [("red", "eligible"), ("pending", "ci_repo_wide")]
)
def test_two_ci_leaves(isolated, tmp_path, clock, other_ci, expected):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(
            api,
            "one",
            {"all": [ARTIFACT, pr_check(kind="ci_green@1"), pr_check(6, kind="ci_green@1")]},
        )
        file(api, clock[0], facts={"prs": [pr(ci="red_shared"), pr(6, ci=other_ci)]})
        refresh(api)
        assert outcome(api)[1] == expected


@pytest.mark.parametrize("ci", ["red_shared", "pending"])
def test_blockers_precede_ci_rules(isolated, tmp_path, clock, ci):
    _, settings = isolated
    configure_attempts(settings)
    with client() as api:
        register(api, tmp_path)
        for key in ("one", "dep", "parked", "held", "unknown"):
            check = (
                {"all": [ARTIFACT, pr_check(kind="ci_green@1"), pr_check(6)]}
                if key == "unknown"
                else fix_ci()
            )
            approved_check(api, key, check)
        add(api, "prerequisite")
        submit(api, "depend", key="dep", dependency_key="prerequisite")
        submit(api, "park", key="parked", reason="later")
        hold(api, "none", "held")
        file(api, clock[0], facts={"prs": [pr(ci=ci)]})
        feed(api, 1)
        opened = observe(api)
        refresh(api)
        assert status(api, opened)["status"] == "applied"
        assert [outcome(api, key)[1] for key in ("one", "dep", "parked", "held", "unknown")] == [
            "attempt_external",
            "dependency_pending",
            "parked",
            "active_hold",
            "source_unavailable",
        ]


@pytest.mark.parametrize(
    ("kind", "overrides", "message"),
    [
        ("ci_green@1", {"base": "main"}, "invalid GitHub check fields"),
        ("pr_merged@1", {"base": "invalid..branch"}, "invalid GitHub check fields"),
        ("pr_merged@1", {"other": True}, "invalid GitHub check fields"),
        ("pr_merged@1", {"repo": "Owner/repo"}, "invalid GitHub repository"),
        ("pr_merged@1", {"pr": True}, "invalid GitHub repository"),
        ("pr_merged@1", {"pr": 0}, "invalid GitHub repository"),
        ("pr_merged@1", {"pr": 10_000_000}, "invalid GitHub repository"),
    ],
)
def test_validate_github_rejection_branches(kind, overrides, message):
    with pytest.raises(ValueError, match=message):
        _validate_github(pr_check(kind=kind) | overrides)
