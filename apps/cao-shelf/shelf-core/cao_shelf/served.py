"""The profile a host ran a call in, and the check of the profile a write expects.

A host can run a call in another profile than the one the page asked for. Hermes: on a secondary
URL connection, Desktop sends a plugin call without the route's profile, so a gateway launched as a
named profile runs even the ``default`` route's call in that named profile. So the host names the
profile it served in every answer (``SERVED_PROFILE``), refusals too, and the page names the
profile it expects in every write (``expect_profile``). A write whose profile is not the served
one, or that names none, is refused before any CAO call (``wrong_profile``): it did not run, so it
is not ``result_unknown``. A host that cannot tell which profile it serves passes ``None``: every
write is refused. The host supplies the name only; these rules are here, for every host.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from .errors import WRONG_PROFILE_MESSAGE, ShelfError

SERVED_PROFILE = "served_profile"
EXPECT_PROFILE = "expect_profile"


def _key(name: Any) -> str:
    """A profile name as hosts compare them (Hermes lowercases profile names)."""
    return name.strip().lower() if isinstance(name, str) else ""


def same_profile(expected: Any, served: Optional[str]) -> bool:
    """True when ``served`` (the host's profile) is the named ``expected`` one."""
    return _key(expected) != "" and _key(expected) == _key(served)


def check_expected(expected: Any, served: Optional[str]) -> None:
    """Refuse (``wrong_profile``) a write that expects another profile than the served one, or
    names none, or one the host cannot tell."""
    if not same_profile(expected, served):
        raise ShelfError("wrong_profile", WRONG_PROFILE_MESSAGE)


def named(answer: Mapping[str, Any], served: Optional[str]) -> Dict[str, Any]:
    """A copy of ``answer`` that names the profile it was served in (a cached shelf is shared)."""
    return {**answer, SERVED_PROFILE: served}
