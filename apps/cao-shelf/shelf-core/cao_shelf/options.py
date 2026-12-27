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
    #: The shelf answer says whether its read shows every session CAO listed (``complete``).
    #: Off: no ``complete`` field.
    complete_reads: bool = False
    #: The snapshot's age is measured on the monotonic clock, and the snapshot is published with
    #: its read time under one lock. Off: the age on the wall clock, published after.
    snapshot_clock: bool = False
    #: The CAO client resolves ``localhost`` once per process and connects to the loopback numbers
    #: it resolved to, so no call with a deadline waits on a resolver. Off: each check resolves
    #: it, and the connect resolves the name. Read by the host's client factories and its
    #: ``ConfigStore`` (``once``).
    loopback_numbers: bool = False


#: All off: Kiro Crew's server, and any host that passes no options.
DEFAULTS = HostOptions()
