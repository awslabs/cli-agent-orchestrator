"""Why a session start failed, as a code a client can act on.

``POST /sessions`` answers a failed create with its usual body (``detail``,
unchanged) and an ``X-CAO-Start-Reason`` header holding a code from
:class:`StartReason` (``docs/api.md``). The code is a header, not a body
field, so the body stays byte-for-byte what it always was. A
client that is not a Python process of this package (the CAO Shelf) chooses its
own message from the code, so it never has to read CAO's wording, which can
echo the request and changes between releases.

The reason is declared where the failure is raised, never recovered from text:
an exception class that knows why a start failed has a ``start_failure()``
method (:class:`StartFailureSource`), a builtin exception is marked by
:func:`declare`, and :func:`start_failure_of` asks the exception for it.
Anything else is ``unknown``. A provider's own readiness wait raises
:func:`provider_not_ready_error`, which says whether that wait follows
``provider_init_timeout`` (the setting, or a profile's override of it) or is a
fixed number of seconds in the provider, so a client can say whether raising
the setting helps, and, when it follows it, the value the wait read and which
setting that value came from (``server`` or ``profile``), so a client names the
one to raise.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Literal, Optional, Protocol, TypeVar, runtime_checkable

#: Where a provider's ``provider_init_timeout`` came from: CAO's server setting, or the started
#: profile's own override of it.
InitTimeoutSettingName = Literal["server", "profile"]
INIT_TIMEOUT_SETTINGS = frozenset({"server", "profile"})


class StartReason(str, Enum):
    """Why ``POST /sessions`` did not start a session. A client must treat a code it does
    not know as ``unknown``: codes can be added."""

    #: A session with that name already exists.
    NAME_TAKEN = "name_taken"
    #: The working directory cannot be used: missing, not a folder, blocked or not expandable.
    DIRECTORY_MISSING = "directory_missing"
    #: The provider is not one this CAO knows.
    PROVIDER_INVALID = "provider_invalid"
    #: The agent profile is not installed for the provider (Kiro: not found, or kiro-cli
    #: started another agent instead and said nothing else of it).
    PROFILE_MISSING = "profile_missing"
    #: The provider did not load an agent profile that is there (Kiro: kiro-cli said the agent
    #: needs upgrading or has an invalid config, the screen showed several agents' headers, or
    #: the session stayed in plan mode).
    PROFILE_NOT_LOADED = "profile_not_loaded"
    #: The profile names an agent CAO refuses to launch (a Kiro fallback agent).
    PROFILE_REFUSED = "profile_refused"
    #: The CLI started, but CAO could not confirm which agent it runs.
    IDENTITY_UNCONFIRMED = "identity_unconfirmed"
    #: The provider's CLI could not be started (missing, or its wrapper unusable).
    PROVIDER_FAILED = "provider_failed"
    #: The CLI started but did not become ready in time.
    PROVIDER_NOT_READY = "provider_not_ready"
    #: The terminal's shell did not become ready, so the CLI was not started.
    SHELL_NOT_READY = "shell_not_ready"
    #: Anything else.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class StartFailure:
    """A start failure's reason and the facts that come with it.

    ``provider`` is set for the provider reasons (``provider_failed``,
    ``provider_not_ready``, ``shell_not_ready``) when the raise site knows it.
    ``init_timeout_follows_setting`` is set only for ``provider_not_ready``.
    ``init_timeout_seconds`` and ``init_timeout_setting`` are set only with
    ``init_timeout_follows_setting`` True, when the raise site says them: the
    ``provider_init_timeout`` value the wait read (seconds), and whether it was
    CAO's server setting (``server``) or the started profile's override
    (``profile``). Some providers read only the server's setting, so a profile's
    override does not change their wait.
    """

    reason: StartReason
    provider: Optional[str] = None
    init_timeout_follows_setting: Optional[bool] = None
    init_timeout_seconds: Optional[int] = None
    init_timeout_setting: Optional[InitTimeoutSettingName] = None

    def as_fields(self) -> Dict[str, Any]:
        """The failure as plain fields (``reason`` and the facts that are set)."""
        fields: Dict[str, Any] = {"reason": self.reason.value}
        if self.provider is not None:
            fields["provider"] = self.provider
        if self.init_timeout_follows_setting is not None:
            fields["init_timeout_follows_setting"] = self.init_timeout_follows_setting
        if self.init_timeout_seconds is not None:
            fields["init_timeout_seconds"] = self.init_timeout_seconds
        if self.init_timeout_setting is not None:
            fields["init_timeout_setting"] = self.init_timeout_setting
        return fields

    def as_headers(self) -> Dict[str, str]:
        """The response headers a failed start carries (``docs/api.md``).

        Only the declared fields go out: a code of :class:`StartReason`, a provider type name, a
        boolean (``true``/``false``), a whole number of seconds and ``server``/``profile``, never
        exception text. The body is left as it was.
        """
        headers = {START_REASON_HEADER: self.reason.value}
        if self.provider is not None and _PROVIDER_NAME.fullmatch(self.provider):
            headers[START_PROVIDER_HEADER] = self.provider
        if self.init_timeout_follows_setting is not None:
            headers[START_INIT_TIMEOUT_FOLLOWS_SETTING_HEADER] = (
                "true" if self.init_timeout_follows_setting else "false"
            )
        seconds = self.init_timeout_seconds
        if isinstance(seconds, int) and not isinstance(seconds, bool) and seconds > 0:
            headers[START_INIT_TIMEOUT_SECONDS_HEADER] = str(seconds)
        if self.init_timeout_setting in INIT_TIMEOUT_SETTINGS:
            headers[START_INIT_TIMEOUT_SETTING_HEADER] = str(self.init_timeout_setting)
        return headers


#: A provider type name, the only kind of ``provider`` a header carries.
_PROVIDER_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")

#: The response headers of a failed start (:meth:`StartFailure.as_headers`).
START_REASON_HEADER = "X-CAO-Start-Reason"
START_PROVIDER_HEADER = "X-CAO-Start-Provider"
START_INIT_TIMEOUT_FOLLOWS_SETTING_HEADER = "X-CAO-Start-Init-Timeout-Follows-Setting"
START_INIT_TIMEOUT_SECONDS_HEADER = "X-CAO-Start-Init-Timeout-Seconds"
START_INIT_TIMEOUT_SETTING_HEADER = "X-CAO-Start-Init-Timeout-Setting"


UNKNOWN_START_FAILURE = StartFailure(StartReason.UNKNOWN)


#: The attribute :func:`declare` sets on an exception.
_DECLARED = "cao_start_failure"

_E = TypeVar("_E", bound=BaseException)


@runtime_checkable
class StartFailureSource(Protocol):
    """An exception class that says why a start failed."""

    def start_failure(self) -> StartFailure: ...


def declare(exc: _E, failure: StartFailure) -> _E:
    """``exc``, declaring ``failure``: ``raise declare(ValueError(...), StartFailure(...))``.

    For a raise site whose exception is a builtin (a ``ValueError``, a ``TimeoutError``): its type,
    text and every handler stay exactly as they were (a failure record names its type, so a new
    subclass would change what it says), and only :func:`start_failure_of` reads the reason.
    """
    setattr(exc, _DECLARED, failure)
    return exc


def start_failure_of(exc: BaseException) -> StartFailure:
    """The reason ``exc`` declares, or ``unknown``. Only the exception itself is asked: an
    exception that wraps another one declares the wrapped reason itself if it keeps it."""
    declared = getattr(exc, _DECLARED, None)
    if isinstance(declared, StartFailure):
        return declared
    if isinstance(exc, StartFailureSource):
        try:
            failure = exc.start_failure()
        except Exception:  # noqa: BLE001 - a broken declaration is not a reason
            return UNKNOWN_START_FAILURE
        if isinstance(failure, StartFailure):
            return failure
    return UNKNOWN_START_FAILURE


def provider_not_ready_error(
    message: str,
    *,
    provider: str,
    follows_init_timeout: bool,
    init_timeout: Optional[float] = None,
    init_timeout_setting: Optional[InitTimeoutSettingName] = None,
) -> TimeoutError:
    """The ``TimeoutError`` of a provider whose CLI was launched and did not become ready in time.

    ``follows_init_timeout`` is True when that wait is ``provider_init_timeout`` (or a profile's
    override), and False when it is a fixed number of seconds in the provider that the setting
    does not change. A wait of ``max(floor, provider_init_timeout)`` follows the setting only
    while the setting is at least the floor (pr-review F5 on c2aa71df): below it the wait was the
    floor, and a raise that stays below the floor changes nothing. The provider says it next to
    the wait it makes.

    ``init_timeout`` is the ``provider_init_timeout`` value that wait read, and
    ``init_timeout_setting`` where that value came from: ``"server"`` (CAO's setting, the only one
    some providers read) or ``"profile"`` (the started profile's override). Both are kept only
    when the wait follows the setting (pr-review F4 on c2aa71df: a client must not tell the user
    to raise a profile's override the provider does not read).
    """
    seconds = int(init_timeout) if follows_init_timeout and init_timeout is not None else None
    return declare(
        TimeoutError(message),
        StartFailure(
            StartReason.PROVIDER_NOT_READY,
            provider=provider,
            init_timeout_follows_setting=follows_init_timeout,
            init_timeout_seconds=seconds if seconds is not None and seconds > 0 else None,
            init_timeout_setting=init_timeout_setting if follows_init_timeout else None,
        ),
    )


def shell_not_ready_error(message: str, *, provider: str) -> TimeoutError:
    """The ``TimeoutError`` of a terminal whose shell did not become ready (the CLI not launched)."""
    return declare(
        TimeoutError(message), StartFailure(StartReason.SHELL_NOT_READY, provider=provider)
    )
