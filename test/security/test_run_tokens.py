"""The run-token store (issue #829): ``security/run_tokens.py``.

A run token is the credential of one script-tier workflow run. These tests cover
the store alone: what a token resolves to, and when it stops resolving. The
route that accepts it is covered in ``test/api/test_run_step_run_token.py``, and
the runner that mints and revokes it in
``test/services/test_script_runner_run_token.py``.
"""

from __future__ import annotations

from typing import Dict, Iterator, List, Optional, Tuple

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cli_agent_orchestrator.security import run_tokens
from cli_agent_orchestrator.security.run_tokens import RunTokenGrant

RUN_IDS = ["run-a", "run-b", "run-c"]


@pytest.fixture(autouse=True)
def _empty_store() -> Iterator[None]:
    _clear()
    yield
    _clear()


def _clear() -> None:
    for run_id in list(run_tokens._digest_by_run):
        run_tokens.revoke_run(run_id)
    assert run_tokens._grant_by_digest == {}
    assert run_tokens._digest_by_run == {}


def test_a_minted_token_resolves_to_its_run_and_generation() -> None:
    token = run_tokens.mint("run-a", "3")
    assert run_tokens.resolve(token) == RunTokenGrant(run_id="run-a", generation="3")


def test_two_tokens_are_never_equal() -> None:
    assert run_tokens.mint("run-a", "1") != run_tokens.mint("run-b", "1")
    assert run_tokens.mint("run-a", "1") != run_tokens.mint("run-a", "1")


def test_a_token_is_long_enough_to_be_unguessable_and_carries_the_prefix() -> None:
    token = run_tokens.mint("run-a", "1")
    assert token.startswith(run_tokens.RUN_TOKEN_PREFIX)
    # 32 random bytes, base64url without padding.
    assert len(token) - len(run_tokens.RUN_TOKEN_PREFIX) == 43
    assert run_tokens.has_run_token_shape(token)


def test_the_store_keeps_no_token_in_the_clear() -> None:
    token = run_tokens.mint("run-a", "1")
    kept = repr((run_tokens._grant_by_digest, run_tokens._digest_by_run))
    assert token not in kept
    assert token[len(run_tokens.RUN_TOKEN_PREFIX) :] not in kept


@pytest.mark.parametrize(
    "other",
    [
        "",
        "not-a-run-token",
        run_tokens.RUN_TOKEN_PREFIX,
        run_tokens.RUN_TOKEN_PREFIX + "A" * 43,
    ],
)
def test_a_string_that_was_never_minted_resolves_to_nothing(other: str) -> None:
    run_tokens.mint("run-a", "1")
    assert run_tokens.resolve(other) is None


def test_a_changed_token_resolves_to_nothing() -> None:
    token = run_tokens.mint("run-a", "1")
    flipped = token[:-1] + ("A" if token[-1] != "A" else "B")
    assert run_tokens.resolve(flipped) is None
    assert run_tokens.resolve(token + "A") is None
    assert run_tokens.resolve(token[:-1]) is None
    assert run_tokens.resolve(token.upper()) is None


def test_revoke_stops_that_token_and_leaves_other_runs_alone() -> None:
    token_a = run_tokens.mint("run-a", "1")
    token_b = run_tokens.mint("run-b", "1")

    run_tokens.revoke(token_a)

    assert run_tokens.resolve(token_a) is None
    assert run_tokens.resolve(token_b) == RunTokenGrant("run-b", "1")
    run_tokens.revoke(token_a)  # a second revoke is harmless
    assert run_tokens.resolve(token_b) == RunTokenGrant("run-b", "1")


def test_minting_again_for_a_run_replaces_its_earlier_token() -> None:
    """A resume: the earlier process's token dies when the new one is minted."""
    first = run_tokens.mint("run-a", "1")
    second = run_tokens.mint("run-a", "2")

    assert run_tokens.resolve(first) is None
    assert run_tokens.resolve(second) == RunTokenGrant("run-a", "2")


def test_revoking_a_replaced_token_keeps_the_newer_one() -> None:
    """The earlier drive's cleanup must not revoke the resumed drive's token."""
    first = run_tokens.mint("run-a", "1")
    second = run_tokens.mint("run-a", "2")

    run_tokens.revoke(first)

    assert run_tokens.resolve(second) == RunTokenGrant("run-a", "2")
    run_tokens.revoke_run("run-a")
    assert run_tokens.resolve(second) is None


def test_revoke_run_stops_the_live_token_and_ignores_an_unknown_run() -> None:
    token_a = run_tokens.mint("run-a", "1")
    token_b = run_tokens.mint("run-b", "1")

    run_tokens.revoke_run("run-a")
    run_tokens.revoke_run("no-such-run")

    assert run_tokens.resolve(token_a) is None
    assert run_tokens.resolve(token_b) == RunTokenGrant("run-b", "1")


# One step of a store history: ("mint", run, generation), ("revoke", index of an
# issued token) or ("revoke_run", run).
_Op = Tuple[str, str, int]

_ops = st.lists(
    st.one_of(
        st.tuples(st.just("mint"), st.sampled_from(RUN_IDS), st.integers(1, 5)),
        st.tuples(st.just("revoke"), st.just(""), st.integers(0, 40)),
        st.tuples(st.just("revoke_run"), st.sampled_from(RUN_IDS), st.just(0)),
    ),
    max_size=40,
)


@given(ops=_ops)
def test_only_the_latest_unrevoked_token_of_a_run_resolves(ops: List[_Op]) -> None:
    """Invariant: after any history of mint, revoke and revoke_run, a token
    resolves if and only if it is the most recently minted token of its run and
    neither it nor its run has been revoked since. It then resolves to exactly
    the run and generation it was minted for. So a run has one live token at
    most, and no history makes a token resolve to another run's grant.
    """
    _clear()
    issued: List[Tuple[str, RunTokenGrant]] = []
    live: Dict[str, Optional[str]] = {}  # the model: run id -> its live token

    for kind, run_id, number in ops:
        if kind == "mint":
            grant = RunTokenGrant(run_id=run_id, generation=str(number))
            token = run_tokens.mint(grant.run_id, grant.generation)
            issued.append((token, grant))
            live[run_id] = token
        elif kind == "revoke" and issued:
            token, grant = issued[number % len(issued)]
            run_tokens.revoke(token)
            if live.get(grant.run_id) == token:
                live[grant.run_id] = None
        elif kind == "revoke_run":
            run_tokens.revoke_run(run_id)
            live[run_id] = None

        for token, grant in issued:
            expected = grant if live.get(grant.run_id) == token else None
            assert run_tokens.resolve(token) == expected

    assert len(run_tokens._grant_by_digest) == sum(1 for t in live.values() if t is not None)
    assert len(run_tokens._digest_by_run) == len(run_tokens._grant_by_digest)
