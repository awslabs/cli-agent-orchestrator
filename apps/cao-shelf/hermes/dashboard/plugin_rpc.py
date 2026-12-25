"""The page's calls to this machine's backend as Hermes plugin RPC methods: ``plugin.cao-shelf.<name>``.

The page reaches the REST routes in ``plugin_api.py`` only on the connection of the focused agent
(Hermes sends ``pluginCtx.rest()`` there). To show and steer the CAO of every connected machine,
the page calls each machine's own gateway with ``host.requestProfile(route, method, params)``, and
that gateway runs the handler here, on that machine. So each machine's backend still talks only to
the CAO on its own loopback; this adds no network path to CAO.

Each method makes the same shelf-core call as the REST route of the same name, with the same
checks. ``history.rows`` and ``history.all`` have no REST route here yet: they call
``Poller.history_rows`` and ``Poller.history_all``, which the history routes of phase 2b (#2036) also
call. The name and the terminal id are checked before the runtime is built, so a bad one never
starts a poller.

Params are a JSON object: ``name``, ``terminal_id``, ``since`` and, for a write, ``body`` (the
REST body, unchanged). The body is nested because the gateway reads two keys at the top level
itself: ``profile`` (the Hermes profile to route to) and ``session_id`` (a chat to authorize). Any
other key is ignored, so a ``profile`` the desktop adds while routing does no harm.

The result is the route's JSON. A refusal is returned, not raised, as the error envelope plus the
route's HTTP ``status``: a raised error becomes the gateway's own ``plugin_rpc_failed`` and the
shelf error code is lost.
"""

from __future__ import annotations

import json
from types import ModuleType
from typing import Any, Callable, Dict

Handler = Callable[..., Dict[str, Any]]


def methods(api: ModuleType) -> Dict[str, Handler]:
    """The RPC handlers by bare method name, over ``api`` (a loaded ``plugin_api`` module).

    ``api`` is passed in, not imported: Hermes loads this folder as part of the plugin package,
    and the tests load ``plugin_api`` as a top-level module. Either copy reads the one runtime
    table in ``cao_shelf.runtimes``.
    """
    # plugin_api put shelf-core on sys.path when it loaded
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

    def shelf(params: Dict[str, Any]) -> Dict[str, Any]:
        since = api._parse_since(params.get("since"))
        return api.runtime()[2].shelf(since)

    def profiles(params: Dict[str, Any]) -> Dict[str, Any]:
        return api.runtime()[3].profiles()

    def history(params: Dict[str, Any]) -> Dict[str, Any]:
        name = check_name(params.get("name"))
        return api.runtime()[2].history(name)

    def history_rows(params: Dict[str, Any]) -> Dict[str, Any]:
        name = check_name(params.get("name"))
        tid = check_terminal_id(params.get("terminal_id"))
        return api.runtime()[2].history_rows(name, tid)

    def history_all(params: Dict[str, Any]) -> Dict[str, Any]:
        return api.runtime()[2].history_all()

    def prompt(params: Dict[str, Any]) -> Dict[str, Any]:
        tid = check_terminal_id(params.get("terminal_id"))
        return api.runtime()[3].prompt(tid)

    def ask(params: Dict[str, Any]) -> Dict[str, Any]:
        name = check_name(params.get("name"))
        sent = body(params)
        return api.runtime()[3].ask(name, sent)

    def answer(params: Dict[str, Any]) -> Dict[str, Any]:
        tid = check_terminal_id(params.get("terminal_id"))
        sent = body(params)
        return api.runtime()[3].answer(tid, sent)

    def start(params: Dict[str, Any]) -> Dict[str, Any]:
        sent = body(params)
        return api.runtime()[3].start(sent)

    def stop_plan(params: Dict[str, Any]) -> Dict[str, Any]:
        sent = body(params)
        return api.runtime()[3].stop_plan(sent)

    def stop_execute(params: Dict[str, Any]) -> Dict[str, Any]:
        sent = body(params)
        return api.runtime()[3].stop_execute(sent)

    def served(name: str, fn: Callable[[Dict[str, Any]], Dict[str, Any]]) -> Handler:
        def handler(params: Any, *, session_id: Any = None, **_kwargs: Any) -> Dict[str, Any]:
            # session_id is None for these calls: the page sends none, so no chat is needed
            try:
                if not isinstance(params, dict):
                    raise ShelfError("invalid_request", "the params must be a JSON object")
                return fn(params)
            except ShelfError as err:
                return {"status": err.http_status, **err.envelope()}
            except Exception as exc:  # the envelope, not the gateway's plugin_rpc_failed
                api.log.error("unhandled %s in plugin.cao-shelf.%s", type(exc).__name__, name)
                return {"status": 500, **ShelfError("internal", "internal error").envelope()}

        handler.__name__ = f"cao_shelf_rpc_{name.replace('.', '_')}"
        return handler

    table: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
        "shelf": shelf,
        "profiles": profiles,
        "history": history,
        "history.rows": history_rows,
        "history.all": history_all,
        "prompt": prompt,
        "ask": ask,
        "answer": answer,
        "start": start,
        "stop.plan": stop_plan,
        "stop.execute": stop_execute,
    }
    return {name: served(name, fn) for name, fn in table.items()}
