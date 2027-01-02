"""What a host turns on beyond the shelf-core behaviour every host shares.

Every option is off by default, and with all of them off the backend behaves as Kiro Crew's server
always has (``http.App`` passes none). The Hermes host turns them on, in one place
(``hermes/dashboard/plugin_api.py``: ``OPTIONS``), for its REST routes and its plugin RPC alike.
A host door's write expiry (``served.expiry_of``) and an answer's check time (``within``) are
not options: only a host that has such a door passes them.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class HostOptions:
    """The host's options. Each one is off (False) unless the host turns it on."""

    #: A write that went to CAO and got no answer (a read timeout, or the connection lost after the
    #: send) is refused with ``result_unknown`` (ask, answer, start), and a stop reports the
    #: outcome ``unknown``. Off: the transport's own code (``cao_timeout``, ``cao_unreachable``),
    #: and a stop's ``failed``.
    result_unknown: bool = False
    #: An ask's checks before its post end within ``actions.ASK_CHECK_SECONDS``, and a stop waits
    #: at most ``actions.STOP_LOCK_WAIT_SECONDS`` for another stop (then checks its plan's expiry
    #: again). Off: neither has a limit.
    write_bounds: bool = False
    #: The CAO client resolves ``localhost`` once per process and connects to the loopback numbers
    #: it resolved to, so no call with a deadline waits on a resolver. Off: each check resolves
    #: it, and the connect resolves the name. Read by the host's client factories and its
    #: ``ConfigStore`` (``once``).
    loopback_numbers: bool = False
    #: A connection to CAO not made within ``cao.CONNECT_TIMEOUT`` is ``cao_unreachable`` with
    #: nothing sent, so a Start that never reached CAO is not ``still_starting`` and an answer that
    #: never reached CAO is not counted as answered. Off: it is ``cao_timeout`` (with
    #: ``loopback_numbers``, one marked as not sent). Read by the host's client factories
    #: (``CaoClient(connect_timeout_not_sent=...)``).
    connect_timeout_not_sent: bool = False
    #: A Start waits as long as CAO says its own clients wait (CAO's ``start_allowance_seconds``
    #: for the profile, plus ``actions.START_SETUP_MARGIN``), its create call's room under a write
    #: expiry is that wait, a Start CAO did not answer says ``detail.reason`` ``still_starting``
    #: (not retryable), and ``/profiles`` says ``start_timeout_seconds``. Off: a Start waits
    #: ``actions.START_READ_TIMEOUT``, never asks CAO for an allowance, and a timeout is the
    #: transport's own code (or ``result_unknown``).
    start_wait_from_cao: bool = False
    #: A refused Start says why (``detail.reason`` and a fixed message for each reason), from the
    #: ``reason`` CAO declares on its error (``actions._start_error``; CAO releases after 2.8.0,
    #: an older CAO's is ``unknown``). Off: one fixed message and ``detail.cao_status`` only.
    start_error_reasons: bool = False
    #: A waiting prompt is read with ``mode=screen`` when CAO has it (``full`` otherwise), and a
    #: Claude Code numbered menu on that screen gets its options as quick answers. The reply adds
    #: the dialog's ``question``, and ``answer_in_terminal`` for a multi-select or multi-question
    #: form, which an answer refuses (``answer_in_terminal``; ``prompts.read_screen``). Off: the
    #: prompt is read with ``mode=full``, only ``prompts.suggest`` answers are offered, the reply
    #: has neither field and an answer is typed.
    screen_prompts: bool = False
    #: A Start can run off the caller's thread (``Actions.start_begin``, ``Actions.start_result``;
    #: ``start_jobs.StartJobs``): the Hermes plugin RPC, whose gateway runs one connection's calls
    #: one after another, answers a Start at once and the page asks its result by key. Off: both
    #: methods refuse (``invalid_request``) and every Start is answered when it ends.
    start_jobs: bool = False


#: All off: Kiro Crew's server, and any host that passes no options.
DEFAULTS = HostOptions()
