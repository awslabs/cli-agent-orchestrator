"""Hermes API for the CAO Shelf, mounted at ``/api/plugins/cao-shelf/``.

The session projection, CAO client and steering checks are the ``cao_shelf``
package shared with the other hosts (``apps/cao-shelf/shelf-core``). This
module only replaces that app's own HTTP server. Remote control (a chat that
forwards to a conductor) is not part of this host.

Authentication is the Hermes server's: its ``auth_middleware`` answers 401 to
every ``/api/`` path, plugin routes included, unless the request carries the
dashboard session token in a header (or, behind the OAuth gate, a session
cookie that the gate refuses on writes from another page). This router adds the
body checks the Kiro server made: the body must be JSON, sent as
``application/json``, at most 64 KiB (refused before it is buffered).

Every CAO call is blocking (``urllib``). The routes run it in the thread pool,
so a slow CAO holds one worker thread, not the Hermes event loop.
"""

from __future__ import annotations

import functools
import importlib.util
import inspect
import json
import logging
import os
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

# The shared cao_shelf package lives in shelf-core, beside the host folders. It is loaded only from
# the repository layout apps/cao-shelf/{hermes,shelf-core}: a copied plugin must not pick up some
# other folder that happens to be named shelf-core.
_HERE = Path(__file__).resolve()
_BACKEND = _HERE.parents[2] / "shelf-core"
if [p.name for p in _HERE.parents[1:4]] != ["hermes", "cao-shelf", "apps"]:
    raise ImportError(f"CAO Shelf: link the plugin to apps/cao-shelf/hermes, not a copy ({_HERE})")
if not (_BACKEND / "cao_shelf" / "__init__.py").is_file():
    raise ImportError(f"CAO Shelf backend not found at {_BACKEND}")
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from cao_shelf import served  # noqa: E402
from cao_shelf.actions import (  # noqa: E402
    Actions,
    CaoWriter,
    check_start_timeout_request,
    check_told_wait,
)
from cao_shelf.cao import CaoClient  # noqa: E402
from cao_shelf.config import ConfigStore  # noqa: E402
from cao_shelf.errors import ShelfError  # noqa: E402
from cao_shelf.ledger import Ledger  # noqa: E402
from cao_shelf.options import HostOptions  # noqa: E402
from cao_shelf.poller import Poller, restart_revision_base  # noqa: E402
from cao_shelf.validation import check_name, check_terminal_id  # noqa: E402

router = APIRouter()
log = logging.getLogger(__name__)

MAX_BODY_BYTES = 64 * 1024

# What this host turns on beyond the shelf-core behaviour it shares with Kiro Crew's server, which
# turns none of it on (cao_shelf/options.py). For the REST routes and the plugin RPC alike.
OPTIONS = HostOptions(
    result_unknown=True,
    write_bounds=True,
    loopback_numbers=True,
    connect_timeout_not_sent=True,
    start_wait_from_cao=True,
    start_error_reasons=True,
    screen_prompts=True,
    start_jobs=True,
)

# One runtime per data directory, in one process. Hermes runs another profile's REST routes in that
# profile's own plugin host (hermes_cli/web_server_plugin_profiles.py), but its plugin RPC in the
# gateway when its plugins.isolation is in_process; plugin_rpc.py refuses those calls, so only the
# process that runs a profile's REST routes builds its runtime. Keying by the directory keeps a
# profile's config, history and CAO address its own. The table is in runtimes.py, beside this file,
# loaded once per process under RUNTIMES_MODULE (_shared_runtimes), so the plugin package's RPC
# methods, which load this file under another module name, share it: one poller per directory,
# whichever door a call came through. Under that, one process per directory: the table takes the
# directory's owner lock before it builds (runtimes.own), so a standalone hermes dashboard or
# hermes serve beside the gateway refuses (runtime_elsewhere) while the gateway owns the directory,
# and the other way round.
RUNTIMES_MODULE = "cao_shelf_hermes_runtimes"


def _shared_runtimes() -> ModuleType:
    """``runtimes.py``, loaded once per process: the module every copy of this file reads. Two
    copies that load it at once each run it; the first one published is kept (``setdefault``), so
    both read that one."""
    loaded = sys.modules.get(RUNTIMES_MODULE)
    if loaded is not None:
        return loaded
    spec = importlib.util.spec_from_file_location(RUNTIMES_MODULE, _HERE.parent / "runtimes.py")
    if spec is None or spec.loader is None:  # pragma: no cover - a .py file always has a spec
        raise ImportError(f"CAO Shelf: cannot load {_HERE.parent / 'runtimes.py'}")
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    return sys.modules.setdefault(RUNTIMES_MODULE, fresh)


_runtimes = _shared_runtimes()


def _data_dir() -> Path:
    override = os.environ.get("CAO_SHELF_DATA_DIR")
    if override and "KIROCREW_SPAWNED" not in os.environ:
        return Path(override)
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "plugin-data" / "cao-shelf"


def _writer(url: str, observer: Any) -> CaoWriter:
    """A CAO writer whose checks of a deadline are on this host's deadline clock."""
    writer = CaoWriter(
        url,
        observer=observer,
        loopback_numbers=OPTIONS.loopback_numbers,
        connect_timeout_not_sent=OPTIONS.connect_timeout_not_sent,
    )
    writer.monotonic = served.monotonic
    return writer


def _build(data: Path) -> tuple:
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    numbers = OPTIONS.loopback_numbers
    config = ConfigStore(data / "config.json", once=numbers)
    ledger = Ledger(data / "ledger.json", enabled=bool(config.get()["persist_history"]))
    # This host turns on the shelf-core behaviours the Kiro Crew host leaves off (OPTIONS), and
    # revisions that a backend restart cannot reuse (revision_base).
    poller = Poller(
        lambda url, obs: CaoClient(
            url,
            observer=obs,
            loopback_numbers=numbers,
            connect_timeout_not_sent=OPTIONS.connect_timeout_not_sent,
        ),
        config.get,
        ledger,
        options=OPTIONS,
        revision_base=restart_revision_base(),
    )
    # a write's deadlines are on one clock that counts a system suspend, the one of its expiry
    # (``served.monotonic``): the actions' checks, and the CAO writer's connect and send checks
    actions = Actions(poller, config.get, _writer, monotonic=served.monotonic, options=OPTIONS)
    poller.start()
    return config, ledger, poller, actions


# the Hermes sub-commands that serve this plugin, as the owner lock names them
_PROCESS_WORDS = ("gateway", "dashboard", "serve")


def _process_kind() -> str:
    """This process as the owner lock names it: ``hermes gateway``, ``hermes dashboard`` or
    ``hermes serve``; a plugin host says so. Only one of those words is taken from the command
    line, wherever it stands, so an option before it (and its value) does not hide it; Hermes
    already drops ``-p``/``--profile`` from ``sys.argv`` (``hermes_cli/main.py``
    ``_apply_profile_override``). Anything else is ``Hermes``."""
    try:
        from hermes_cli.plugin_isolation import HOST_PROCESS_ENV

        if os.environ.get(HOST_PROCESS_ENV) == "1":
            return "Hermes plugin host"
    except Exception:  # an older or newer Hermes: the command line still names it
        pass
    word = next((w for w in sys.argv[1:] if w in _PROCESS_WORDS), None)
    return f"hermes {word}" if word else "Hermes"


def runtime() -> tuple:
    """``(config, ledger, poller, actions)`` for the data directory of this request's profile;
    ``runtime_elsewhere`` while another process owns that directory."""
    return _runtimes.runtime_for(_data_dir().resolve(), _build, _process_kind)


def reset_runtime_for_tests() -> None:
    """Stop every cached poller, drop the runtimes and give up the directories' locks."""
    with _runtimes.RUNTIMES_LOCK:
        built = list(_runtimes.RUNTIMES.values())
    for each in built:
        each[2].stop()
        each[3].forget_start_jobs()
    _runtimes.release_for_tests()


def _fail(err: ShelfError) -> JSONResponse:
    return JSONResponse(status_code=err.http_status, content=err.envelope())


def _internal(where: str, exc: Exception) -> JSONResponse:
    log.error("unhandled %s in %s", type(exc).__name__, where)
    return _fail(ShelfError("internal", "internal error"))


def _route_path(request: Request) -> str:
    """The route template (``/sessions/{name}/ask``), as the Kiro server logged it."""
    route = request.scope.get("route")
    return getattr(route, "path", "") or request.url.path


def _guard(fn: Callable[..., Dict[str, Any]]) -> Callable[..., Any]:
    """Map errors onto the envelope without hiding the route's signature from FastAPI.

    The route stays sync, so FastAPI runs it in the thread pool.
    """

    @functools.wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ShelfError as err:
            return _fail(err)
        except Exception as exc:  # the envelope, not a bare 500
            return _internal(fn.__name__, exc)

    setattr(wrapped, "__signature__", inspect.signature(fn))
    return wrapped


def _since(request: Request) -> Optional[int]:
    return _parse_since(request.query_params.get("since"))


def _parse_since(raw: Any) -> Optional[int]:
    """``since`` from a query string, or (RPC) a JSON number; None or empty is a full read."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        raw = str(raw)
    if not isinstance(raw, str) or re.fullmatch(r"[0-9]{1,12}", raw) is None:
        raise ShelfError("invalid_request", "since must be a revision number")
    return int(raw)


def _too_large() -> ShelfError:
    return ShelfError("invalid_request", "the request body is too large", http_status=413)


async def _read_capped(request: Request) -> bytes:
    """The body, refused once it passes ``MAX_BODY_BYTES`` and never buffered past that.

    A ``Content-Length`` above the limit is refused before any read; a body without one
    (chunked) is read chunk by chunk and refused as soon as it passes the limit.
    """
    length = request.headers.get("content-length")
    if length is not None:
        if re.fullmatch(r"[0-9]{1,10}", length) is None:
            raise ShelfError("invalid_request", "the Content-Length is not a number")
        if int(length) > MAX_BODY_BYTES:
            raise _too_large()
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise _too_large()
        chunks.append(chunk)
    return b"".join(chunks)


async def _body(request: Request) -> Dict[str, Any]:
    """The JSON object a write route was sent; an empty body is ``{}``, as in the Kiro server."""
    raw = await _read_capped(request)
    if not raw:
        return {}
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media != "application/json":
        raise ShelfError(
            "invalid_request", "the body must be sent as application/json", http_status=415
        )
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ShelfError("invalid_request", "the body is not valid JSON") from None
    return _object(body)


def _object(body: Any) -> Dict[str, Any]:
    """The body of a write, which must be a JSON object (a route's or an RPC method's)."""
    if not isinstance(body, dict):
        raise ShelfError("invalid_request", "the body must be a JSON object")
    return body


async def _write(request: Request, fn: Callable[[Dict[str, Any]], Any]) -> Any:
    """Read the body on the event loop, then run the blocking CAO call in the thread pool."""
    try:
        body = await _body(request)
        return await run_in_threadpool(fn, body)
    except ShelfError as err:
        return _fail(err)
    except Exception as exc:
        return _internal(_route_path(request), exc)


@router.get("/shelf")
@_guard
def shelf(request: Request) -> Dict[str, Any]:
    # this backend's clock as it answers (served_at), as the RPC door names it: for the page's
    # Start anyway mark only. REST writes take no expires_at (shelf-core/api-contract.md)
    return served.stamped(runtime()[2].shelf(_since(request)))


@router.get("/status")
@_guard
def status() -> Dict[str, Any]:
    from cao_shelf import __version__

    return {"version": __version__, "host": "hermes", **runtime()[2].status()}


@router.get("/config")
@_guard
def config_get() -> Dict[str, Any]:
    return runtime()[0].get()


def _config_update(body: Dict[str, Any]) -> Dict[str, Any]:
    config, ledger, poller, _actions = runtime()
    out = config.update(body)
    ledger.set_enabled(bool(out["persist_history"]))
    poller.wake()
    return out


@router.put("/config")
async def config_put(request: Request) -> Any:
    return await _write(request, _config_update)


@router.get("/profiles")
@_guard
def profiles() -> Dict[str, Any]:
    return runtime()[3].profiles()


@router.get("/profiles/{name}/start-timeout")
@_guard
def profile_start_timeout(name: str, idempotency_key: Optional[str] = None) -> Dict[str, Any]:
    """The Start wait for one profile, from CAO's own allowance: the page asks right before a
    Start, with the dialog's ``idempotency_key``, and that Start waits exactly this long, so the
    page (which waits longer) never gives up first. An error when CAO's allowance cannot be read;
    the page then does not send the Start."""
    # checked before runtime(), so a bad name or key never builds the runtime or starts its poller
    check_start_timeout_request(name, idempotency_key)
    return runtime()[3].profile_start_timeout(name, idempotency_key)


@router.get("/history")
@_guard
def history_all() -> Dict[str, Any]:
    return runtime()[2].history_all()


@router.get("/sessions/{name}/history")
@_guard
def history(name: str) -> Dict[str, Any]:
    # checked before runtime(), so a bad name never builds the runtime or starts its poller
    bare = check_name(name)
    return runtime()[2].history(bare)


@router.get("/sessions/{name}/history/{terminal_id}/rows")
@_guard
def history_rows(name: str, terminal_id: str) -> Dict[str, Any]:
    bare = check_name(name)
    tid = check_terminal_id(terminal_id)
    return runtime()[2].history_rows(bare, tid)


@router.get("/terminals/{terminal_id}/prompt")
@_guard
def prompt(terminal_id: str) -> Dict[str, Any]:
    return runtime()[3].prompt(terminal_id)


@router.post("/sessions/{name}/ask")
async def ask(name: str, request: Request) -> Any:
    return await _write(request, lambda body: runtime()[3].ask(name, body))


@router.post("/terminals/{terminal_id}/answer")
async def answer(terminal_id: str, request: Request) -> Any:
    return await _write(request, lambda body: runtime()[3].answer(terminal_id, body))


@router.post("/sessions", status_code=201)
async def start(request: Request) -> Any:
    # the wait the page was told (its lookup), carried with the Start (Copilot 5097499269)
    told = request.query_params.get("start_timeout_seconds")
    return await _write(
        request, lambda body: runtime()[3].start(body, told_wait=check_told_wait(told))
    )


@router.post("/stop/plan")
async def stop_plan(request: Request) -> Any:
    return await _write(request, lambda body: runtime()[3].stop_plan(body))


@router.post("/stop/execute")
async def stop_execute(request: Request) -> Any:
    return await _write(request, lambda body: runtime()[3].stop_execute(body))
