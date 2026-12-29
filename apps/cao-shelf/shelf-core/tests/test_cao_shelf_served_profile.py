"""The profile a host ran a call in (PR #2040 review round 5, Copilot 5063708307).

A host can run a call in another profile than the one the page asked for: a Hermes gateway
launched as a named profile serves a secondary URL connection's ``default`` route in that named
profile. So the host names the profile it served in every answer (``served_profile``), and a write
names the profile it expects (``expect_profile``). A write whose profile is not the served one, or
that names none, is refused with ``wrong_profile`` before any CAO call: it did not run, so it is
not ``result_unknown``. These are shelf-core rules; the host only supplies the profile's name.
"""

from __future__ import annotations

from typing import Any, Optional

import pytest
from cao_shelf import served
from cao_shelf.errors import HTTP_STATUS, WRONG_PROFILE_MESSAGE, ShelfError
from cao_shelf_support import validate_hermes as validate


def test_wrong_profile_is_a_code_of_the_contract() -> None:
    assert HTTP_STATUS["wrong_profile"] == 409
    e = ShelfError("wrong_profile", WRONG_PROFILE_MESSAGE)
    assert e.retryable is False
    validate("errors.schema.json", e.envelope())
    assert "nothing was done" in WRONG_PROFILE_MESSAGE


@pytest.mark.parametrize(
    ("expected", "got"),
    [("default", "default"), ("work", "work"), ("Work", "work"), (" default ", "default")],
)
def test_a_write_for_the_served_profile_passes(expected: str, got: str) -> None:
    served.check_expected(expected, got)


@pytest.mark.parametrize(
    ("expected", "got"),
    [
        ("default", "work"),  # a gateway launched as `work` serving the `default` route
        ("work", "default"),
        (None, "default"),  # a write that names no profile
        ("", "default"),
        (7, "default"),
        ("default", None),  # the host could not tell which profile it serves
        ("default", ""),
    ],
)
def test_a_write_for_another_profile_is_refused(expected: Any, got: Optional[str]) -> None:
    with pytest.raises(ShelfError) as exc:
        served.check_expected(expected, got)
    assert (exc.value.code, exc.value.message) == ("wrong_profile", WRONG_PROFILE_MESSAGE)


def test_an_answer_names_the_profile_it_was_served_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(served, "wall", lambda: 1.5)  # and the backend's clock (ms): round 10
    body = {"sessions": []}
    out = served.named(body, "work")
    assert out == {"sessions": [], served.SERVED_PROFILE: "work", served.SERVED_AT: 1500}
    assert body == {"sessions": []}, "the answer is a copy: a cached shelf is not changed"
    assert served.named({"a": 1}, None) == {"a": 1, "served_profile": None, "served_at": 1500}
