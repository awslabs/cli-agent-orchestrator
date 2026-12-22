"""GitHub observations through the backlog API, using an isolated database."""

import json
from test.api.test_backlog import (  # noqa: F401
    WORKPLACE,
    client,
    configure,
    isolated,
    refresh,
    register,
    status,
)
from test.api.test_backlog_attempts import clock, feed  # noqa: F401
from uuid import uuid4

import pytest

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
