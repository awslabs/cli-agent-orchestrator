"""The page's calls to this machine's backend as Hermes plugin RPC methods: ``plugin.cao-shelf.<name>``.

The page reaches the REST routes in ``plugin_api.py`` only on the connection of the focused agent
(Hermes sends ``pluginCtx.rest()`` there). To show and steer the CAO of every connected machine,
the page calls each machine's own gateway with ``host.requestProfile(route, method, params)``, and
that gateway runs the handler here, on that machine. So each machine's backend still talks only to
the CAO on its own loopback; this adds no network path to CAO.

Who can call: a call names no chat, so the gateway checks only ``session:control``
(``gateway/session_plugin_rpc.py`` ``call_plugin_rpc``) and gives the handler no caller. Hermes
grants it only to operator connections (``gateway/session_controls.py`` ``AuthorityConnection``:
an ``interactive`` ticket, or a socket the dashboard's ``/api/ws`` gate admitted); a launched
worker's ticket carries only ``worker:adopt``. Those are the clients the dashboard's auth lets
reach the REST routes, so this door reaches no one the routes do not.

Each method makes the same shelf-core call as its REST route, with the same checks
(``shelf-core/api-contract.md``, "Hermes plugin RPC methods", lists them): ``profiles.start_timeout``
is the ``/profiles/{name}/start-timeout`` route (the Start wait from this machine's CAO); ``history``,
``history.rows`` and ``history.all`` are the history routes of phase 2b. The name, the terminal
id and a Start wait lookup's profile name and key are checked before the runtime is built, so a bad
one never starts a poller.

Params are a JSON object: ``name``, ``terminal_id``, ``since`` and, for a write, ``body`` (the
REST body, unchanged), ``expect_profile`` and ``expires_at`` (both below). The body is nested because the gateway reads two keys at the top level
itself: ``profile`` (the Hermes profile to route to) and ``session_id`` (a chat to authorize). Any
other key is ignored, so a ``profile`` the desktop adds while routing does no harm.

The result is the route's JSON. A refusal is returned, not raised, as the error envelope plus the
route's HTTP ``status``: a raised error becomes the gateway's own ``plugin_rpc_failed`` and the
shelf error code is lost.

One owner per profile directory: a call is served only in the process that runs the same
profile's REST routes (``_not_owner``). Elsewhere it is refused with ``runtime_elsewhere`` before
anything else, and no runtime is built.

The profile the call ran in: every answer, refusals too, names the Hermes profile whose home this
call is served in (``served_profile``, from ``_served_profile``), and every write must name the
profile its route is for (``expect_profile``, the route's ``targetProfile``). A write for another
profile, or for none, is refused with ``wrong_profile`` before any CAO call (shelf-core's
``served.check_expected``). On a secondary URL connection Desktop sends the call without the
route's profile, so a gateway launched as a named profile would run the ``default`` route's call in
that named profile: its writes are refused, and the page shows its reads as another profile.

A Start off the lane: the gateway runs one connection's calls one after another (below), and a
Start waits for CAO for its whole Start wait (minutes), so a ``start`` sent with ``background``
true runs on a worker thread (shelf-core ``start_jobs``) and answers at once
(``{"state": "running", "idempotency_key": key}``). The page then reads ``start.result`` with the
key, a short read, until it is ``done`` (the Start's answer) or ``failed`` (its refusal, nested as
``failure``: status and envelope; ``result_unknown`` for a key this backend does not hold, as after
a restart). Meanwhile the machine's other calls run. A ``start`` without ``background`` (an older
page) is answered when it ends, as before; the REST route always is (its calls run in parallel, in
the thread pool).

The time a write expires: the gateway runs one connection's calls one after another
(``tui_gateway/ws.py``, ``_WSDispatchLanes``: the serial lane drains in arrival order), so a write
can wait behind another call and run after the page stopped waiting for it. Every answer names
this backend's clock (``served_at``), and every write the time the page stops waiting for it in
that clock (``expires_at``). The rule is shelf-core's (``served.expiry_of``, ``Actions._room``):
a write that comes later is refused (``request_expired``, nothing sent), and each CAO call of it
ends by then. This layer only passes the value through.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Dict, Optional

Handler = Callable[..., Dict[str, Any]]
# a method of the table: the params, and a write's expiry (monotonic; None for a read)
Method = Callable[[Dict[str, Any], Optional[float]], Dict[str, Any]]

# The methods that change CAO (or plan to): each must name the profile its route is for.
WRITES = frozenset({"ask", "answer", "start", "stop.plan", "stop.execute"})

# ``runtime_elsewhere`` when this Hermes cannot tell which process owns the profile's data
# (``_not_owner``): refused, never served, so no second owner can start. A Hermes older than the
# plugin lacks the names; a newer one may have renamed them (pr-review F2). The page shows it whole
# as the machine's status line (at most 300 characters).
RUNTIME_UNKNOWN_MESSAGE = (
    "This Hermes version does not tell the CAO Shelf which process runs this profile's shelf, so "
    "this page does not call it here. If this Hermes is older than the plugin, update Hermes on "
    "this machine; if it is newer, update the CAO Shelf plugin."
)


def _not_owner(api: ModuleType) -> Optional[str]:
    """None when this process owns the CAO Shelf of the profile the call is for, else the text of
    the ``runtime_elsewhere`` refusal.

    Hermes runs a secondary profile's REST routes in that profile's plugin host whatever its
    ``plugins.isolation`` (``hermes_cli/web_server_plugin_profiles.py``), but with the default
    ``in_process`` it runs the profile's plugin RPC here, in the gateway. A runtime built here would
    be a second owner of that profile's ``plugin-data/cao-shelf``: two config caches, two ledger
    writers. So a call is served only inside a plugin host (``HOST_PROCESS_ENV`` is "1"; the host
    serves one profile, and that profile's REST routes too), or when ``secondary_profile_home()``,
    the rule the REST routes are dispatched by, says this process runs the profile's routes itself.
    Asked at each call: the gateway enters the called profile's scope per call (sibling dispatch,
    ``gateway/session_controls.py`` ``_dispatch_scope``), and ``runtime()`` keys by that scope too.

    A Hermes without these names (renamed or moved), or one where they raise, is refused, never
    served: a warning once per process names what was missing.

    Remove this check once Hermes runs a secondary profile's plugin RPC in its plugin host:
    https://github.com/NousResearch/hermes-agent/issues/176343
    """
    from cao_shelf.errors import RUNTIME_ELSEWHERE_MESSAGE

    try:
        from hermes_cli.plugin_isolation import HOST_PROCESS_ENV

        if os.environ.get(HOST_PROCESS_ENV) == "1":
            return None
        from hermes_cli.web_server_plugin_profiles import secondary_profile_home

        return None if secondary_profile_home() is None else RUNTIME_ELSEWHERE_MESSAGE
    except Exception as exc:  # unknown: fail closed
        with api._runtimes.RUNTIMES_LOCK:
            first = "owner_unknown" not in api._runtimes.WARNED
            api._runtimes.WARNED.add("owner_unknown")
        if first:
            api.log.warning(
                "CAO Shelf: refusing plugin.cao-shelf.* calls in this process: cannot tell whether it "
                "owns the profile's shelf (%s: %s)",
                type(exc).__name__,
                exc,
            )
        return RUNTIME_UNKNOWN_MESSAGE


def _served_profile(api: ModuleType) -> Optional[str]:
    """The Hermes profile whose home this call is served in, named as Hermes names it: the
    ``<name>`` of ``<root>/profiles/<name>``, else ``default`` (``hermes_constants``:
    ``get_hermes_home()``, the profile scope's override else the process's home, and
    ``profile_layout_name()``; ``gateway/host_attach.py`` ``profile_name_for_home`` does the same).
    None when this Hermes cannot tell (renamed, or raises): every write is refused, warned once."""
    try:
        from hermes_constants import get_hermes_home, profile_layout_name

        return profile_layout_name(Path(get_hermes_home())) or "default"
    except Exception as exc:  # unknown: no write runs
        with api._runtimes.RUNTIMES_LOCK:
            first = "profile_unknown" not in api._runtimes.WARNED
            api._runtimes.WARNED.add("profile_unknown")
        if first:
            api.log.warning(
                "CAO Shelf: refusing plugin.cao-shelf.* writes in this process: cannot tell which "
                "Hermes profile it serves (%s: %s)",
                type(exc).__name__,
                exc,
            )
        return None


def methods(api: ModuleType) -> Dict[str, Handler]:
    """The RPC handlers by bare method name, over ``api`` (a loaded ``plugin_api`` module).

    ``api`` is passed in, not imported: Hermes loads this folder as part of the plugin package,
    and the tests load ``plugin_api`` as a top-level module. Either copy reads the one runtime
    table in ``runtimes.py`` (``plugin_api.RUNTIMES_MODULE``).
    """
    # plugin_api put shelf-core on sys.path when it loaded
    from cao_shelf import served as served_rule
    from cao_shelf.actions import (
        ANSWER_CHECK_SECONDS,
        check_start_key,
        check_start_timeout_request,
    )
    from cao_shelf.errors import ShelfError
    from cao_shelf.validation import check_name, check_terminal_id

    def body(params: Dict[str, Any]) -> Dict[str, Any]:
        """The REST body: absent is ``{}``; else a JSON object of at most the routes' 64 KiB."""
        if "body" not in params:
            return {}
        value = api._object(params["body"])
        # surrogatepass: a lone surrogate (a JSON "\ud800" escape) is counted, as the route counts
        # the raw bytes; the body checks after this one treat it as the route does
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        size = len(text.encode("utf-8", "surrogatepass"))
        if size > api.MAX_BODY_BYTES:
            raise api._too_large()
        return value

    def shelf(params: Dict[str, Any], _: Optional[float]) -> Dict[str, Any]:
        since = api._parse_since(params.get("since"))
        return api.runtime()[2].shelf(since)

    def profiles(params: Dict[str, Any], _: Optional[float]) -> Dict[str, Any]:
        return api.runtime()[3].profiles()

    def profile_start_timeout(params: Dict[str, Any], _: Optional[float]) -> Dict[str, Any]:
        # the Start wait of one profile on THIS machine, from this machine's CAO; the page asks the
        # machine it sends the Start to, right before it, with the dialog's key. The name and the
        # key are checked before the runtime, as the other methods check theirs.
        name, key = params.get("name"), params.get("idempotency_key")
        check_start_timeout_request(name, key)
        return api.runtime()[3].profile_start_timeout(name, key)

    def history(params: Dict[str, Any], _: Optional[float]) -> Dict[str, Any]:
        name = check_name(params.get("name"))
        return api.runtime()[2].history(name)

    def history_rows(params: Dict[str, Any], _: Optional[float]) -> Dict[str, Any]:
        name = check_name(params.get("name"))
        tid = check_terminal_id(params.get("terminal_id"))
        return api.runtime()[2].history_rows(name, tid)

    def history_all(params: Dict[str, Any], _: Optional[float]) -> Dict[str, Any]:
        return api.runtime()[2].history_all()

    def prompt(params: Dict[str, Any], _: Optional[float]) -> Dict[str, Any]:
        tid = check_terminal_id(params.get("terminal_id"))
        return api.runtime()[3].prompt(tid)

    def ask(params: Dict[str, Any], expiry: Optional[float]) -> Dict[str, Any]:
        name = check_name(params.get("name"))
        sent = body(params)
        return api.runtime()[3].ask(name, sent, expiry=expiry)

    def answer(params: Dict[str, Any], expiry: Optional[float]) -> Dict[str, Any]:
        tid = check_terminal_id(params.get("terminal_id"))
        sent = body(params)
        # the page's deadline counts this budget: the wait for another answer and the checks end
        # by it, or nothing is typed (the REST route has no deadline, so it waits as before)
        return api.runtime()[3].answer(tid, sent, within=ANSWER_CHECK_SECONDS, expiry=expiry)

    def start(params: Dict[str, Any], expiry: Optional[float]) -> Dict[str, Any]:
        sent = body(params)
        if params.get("background") is True:
            # off the gateway's serial lane: the Start runs on a worker and this answers at once
            # (``running``); the page asks ``start.result`` with its key (#2048, pr-review F1)
            return api.runtime()[3].start_begin(sent, expiry=expiry)
        return api.runtime()[3].start(sent, expiry=expiry)

    def start_result(params: Dict[str, Any], _: Optional[float]) -> Dict[str, Any]:
        key = check_start_key(params.get("idempotency_key"))
        return api.runtime()[3].start_result(key)

    def stop_plan(params: Dict[str, Any], expiry: Optional[float]) -> Dict[str, Any]:
        sent = body(params)
        return api.runtime()[3].stop_plan(sent, expiry=expiry)

    def stop_execute(params: Dict[str, Any], expiry: Optional[float]) -> Dict[str, Any]:
        sent = body(params)
        return api.runtime()[3].stop_execute(sent, expiry=expiry)

    def served(name: str, fn: Method) -> Handler:
        def handler(params: Any, *, session_id: Any = None, **_kwargs: Any) -> Dict[str, Any]:
            # session_id is None for these calls: the page sends none, so no chat is needed
            profile = _served_profile(api)
            try:
                # first: in a process that is not the owner, nothing about the call matters
                refusal = _not_owner(api)
                if refusal is not None:
                    raise ShelfError("runtime_elsewhere", refusal)
                if not isinstance(params, dict):
                    raise ShelfError("invalid_request", "the params must be a JSON object")
                expiry = None
                if name in WRITES:
                    served_rule.check_expected(params.get(served_rule.EXPECT_PROFILE), profile)
                    # before anything else of it: a write that comes too late does nothing
                    expiry = served_rule.expiry_of(params.get(served_rule.EXPIRES_AT))
                answer = fn(params, expiry)
            except ShelfError as err:
                answer = {"status": err.http_status, **err.envelope()}
            except Exception as exc:  # the envelope, not the gateway's plugin_rpc_failed
                api.log.error("unhandled %s in plugin.cao-shelf.%s", type(exc).__name__, name)
                answer = {"status": 500, **ShelfError("internal", "internal error").envelope()}
            return served_rule.named(answer, profile)

        handler.__name__ = f"cao_shelf_rpc_{name.replace('.', '_')}"
        return handler

    table: Dict[str, Method] = {
        "shelf": shelf,
        "profiles": profiles,
        "profiles.start_timeout": profile_start_timeout,
        "history": history,
        "history.rows": history_rows,
        "history.all": history_all,
        "prompt": prompt,
        "ask": ask,
        "answer": answer,
        "start": start,
        "start.result": start_result,
        "stop.plan": stop_plan,
        "stop.execute": stop_execute,
    }
    return {name: served(name, fn) for name, fn in table.items()}
