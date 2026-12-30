"""The profile a host ran a call in, and the check of the profile a write expects.

A host can run a call in another profile than the one the page asked for. Hermes: on a secondary
URL connection, Desktop sends a plugin call without the route's profile, so a gateway launched as a
named profile runs even the ``default`` route's call in that named profile. So the host names the
profile it served in every answer (``SERVED_PROFILE``), refusals too, and the page names the
profile it expects in every write (``expect_profile``). A write whose profile is not the served
one, or that names none, is refused before any CAO call (``wrong_profile``): it did not run, so it
is not ``result_unknown``. A host that cannot tell which profile it serves passes ``None``: every
write is refused. The host supplies the name only; these rules are here, for every host.

The time a write expires, for a host door whose calls can wait before they run (Hermes plugin RPC:
the gateway runs a connection's calls one after another, so a write can run after the page gave up
on it). Every answer names this backend's wall-clock time (``SERVED_AT``, ms), and every write the
time the page stops waiting for it, in that clock (``EXPIRES_AT``: the page estimates this
backend's clock from ``served_at``). A write that comes later is refused before anything
(``request_expired``: nothing was sent); else its time left becomes a deadline on this host's
deadline clock (``expiry_of``, ``monotonic``), and ``Actions`` makes a CAO call of it only when that
call can end by then. So a write sends nothing after its ``expires_at``, with two limits: a jump
of this backend's wall clock between the page's last answer and the write's start moves that time,
and a suspend or pause between the last check and the send lets that send go out late (CAO takes
no deadline, so the check and the send stay two steps).

The deadline clock counts a system suspend, as the wall clock does (Copilot 5071889853):
``time.monotonic`` stops while the machine sleeps (Linux ``CLOCK_MONOTONIC``; macOS
``mach_absolute_time``), so a deadline that passed in a suspend would still be ahead after the
resume. The Hermes host gives this one clock to ``Actions`` and to its CAO clients
(``hermes/dashboard/plugin_api.py``), so every check of a write's deadline counts the suspend. A
socket's own wait (a connect, a send, a receive) is the kernel's and does not: a request already
on the wire when the machine sleeps ends as it does now, and its result is not known.

The Hermes REST shelf route names ``served_at`` too (``stamped``), for one use only: the page's
Start anyway mark. REST writes take no ``expires_at``: they are not queued behind other calls.
"""

from __future__ import annotations

import functools
import math
import sys
import time
from typing import Any, Callable, Dict, Mapping, Optional

from .errors import REQUEST_EXPIRED_MESSAGE, WRONG_PROFILE_MESSAGE, ShelfError

SERVED_PROFILE = "served_profile"
EXPECT_PROFILE = "expect_profile"
SERVED_AT = "served_at"
EXPIRES_AT = "expires_at"


def wall() -> float:
    """This backend's wall clock (s): the clock of ``served_at`` and ``expires_at``."""
    return time.time()


#: The clock on each platform that counts a system suspend and never goes back. Linux:
#: ``CLOCK_BOOTTIME`` (``time.monotonic`` is ``CLOCK_MONOTONIC``, which stops in a suspend).
#: macOS: ``CLOCK_MONOTONIC``, which counts sleep (``time.monotonic`` is ``mach_absolute_time``,
#: which does not).
_SUSPEND_CLOCKS = {"linux": "CLOCK_BOOTTIME", "darwin": "CLOCK_MONOTONIC"}


def suspend_aware(platform: str = sys.platform) -> Callable[[], float]:
    """The deadline clock for ``platform``: the one of ``_SUSPEND_CLOCKS``, else (another
    platform, or a system that does not have that clock) ``time.monotonic``."""
    number = getattr(time, _SUSPEND_CLOCKS.get(platform, ""), None)
    if number is None:
        return time.monotonic
    clock = functools.partial(time.clock_gettime, number)
    try:
        clock()
    except OSError:
        return time.monotonic
    return clock


_CLOCK = suspend_aware()


def monotonic() -> float:
    """The clock of a write's deadlines (s): ``expiry_of``, and the Hermes host's ``Actions`` and
    CAO clients. It counts a system suspend (``suspend_aware``)."""
    return _CLOCK()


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


def stamped(answer: Mapping[str, Any]) -> Dict[str, Any]:
    """A copy of ``answer`` (a cached shelf is shared) with this backend's time as it is answered
    (``served_at``, ms)."""
    return {**answer, SERVED_AT: int(wall() * 1000)}


def named(answer: Mapping[str, Any], served: Optional[str]) -> Dict[str, Any]:
    """``stamped``, also naming the profile the answer was served in."""
    return {**stamped(answer), SERVED_PROFILE: served}


def expiry_of(expires_at: Any) -> float:
    """The deadline (on ``monotonic``) of a write whose page stops waiting at ``expires_at`` (this
    backend's wall clock, ms). Refused before anything: not a finite number, or an integer no
    float can hold (``10**400``; ``invalid_request``), or already past (``request_expired``:
    nothing was sent)."""
    bad = ShelfError("invalid_request", "expires_at must be a time in milliseconds")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        raise bad
    try:
        ms = float(expires_at)
    except OverflowError:  # Copilot 5065564122
        raise bad from None
    if not math.isfinite(ms):
        raise bad
    # the monotonic clock first: a pause before the wall clock is read shortens the time left,
    # never lengthens it (Copilot 5064659230)
    mono = monotonic()
    left = ms / 1000.0 - wall()
    if left <= 0:
        raise ShelfError("request_expired", REQUEST_EXPIRED_MESSAGE)
    return mono + left
