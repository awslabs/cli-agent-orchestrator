"""Hermes API for the CAO Shelf, mounted at ``/api/plugins/cao-shelf/``.

The session projection, CAO client and steering checks are the ``cao_shelf``
package shared with the Kiro Crew app (``examples/kiro-crew-cao-shelf``). This
module only replaces that app's own HTTP server: Hermes already authenticates
the desktop, and the page talks to CAO through these routes. Remote control
(a chat that forwards to a conductor) is not part of this host.
"""

from __future__ import annotations

import functools
import inspect
import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

_BACKEND = Path(__file__).resolve().parents[2] / "kiro-crew-cao-shelf" / "backend"
if not (_BACKEND / "cao_shelf" / "__init__.py").is_file():
    raise ImportError(f"CAO Shelf backend not found at {_BACKEND}")
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from cao_shelf.actions import Actions, CaoWriter  # noqa: E402
from cao_shelf.cao import CaoClient  # noqa: E402
from cao_shelf.config import ConfigStore  # noqa: E402
from cao_shelf.errors import ShelfError  # noqa: E402
from cao_shelf.ledger import Ledger  # noqa: E402
from cao_shelf.poller import Poller  # noqa: E402

router = APIRouter()

_lock = threading.Lock()
_built: Optional[tuple] = None


def _data_dir() -> Path:
    override = os.environ.get("CAO_SHELF_DATA_DIR")
    if override and "KIROCREW_SPAWNED" not in os.environ:
        return Path(override)
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "plugin-data" / "cao-shelf"


def _build() -> tuple:
    data = _data_dir()
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = ConfigStore(data / "config.json")
    ledger = Ledger(data / "ledger.json", enabled=bool(config.get()["persist_history"]))
    poller = Poller(
        lambda url, obs: CaoClient(url, observer=obs),
        config.get,
        ledger,
    )
    actions = Actions(
        poller,
        config.get,
        lambda url, obs: CaoWriter(url, observer=obs),
    )
    poller.start()
    return config, ledger, poller, actions


def runtime() -> tuple:
    """``(config, ledger, poller, actions)``, built once per process."""
    global _built
    with _lock:
        if _built is None:
            _built = _build()
        return _built


def reset_runtime_for_tests() -> None:
    """Drop the cached runtime so a test can point ``CAO_SHELF_DATA_DIR`` elsewhere."""
    global _built
    with _lock:
        if _built is not None:
            _built[2].stop()
        _built = None


def _fail(err: ShelfError) -> JSONResponse:
    return JSONResponse(status_code=err.http_status, content=err.envelope())


def _guard(fn: Callable[..., Dict[str, Any]]) -> Callable[..., Any]:
    """Catch ``ShelfError`` without hiding the route's signature from FastAPI."""

    @functools.wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ShelfError as err:
            return _fail(err)

    setattr(wrapped, "__signature__", inspect.signature(fn))
    return wrapped


def _since(request: Request) -> Optional[int]:
    raw = request.query_params.get("since")
    if raw is None or raw == "":
        return None
    if not raw.isdigit() or len(raw) > 12:
        raise ShelfError("invalid_request", "since must be a revision number")
    return int(raw)


def _body(request_body: Any) -> Dict[str, Any]:
    if not isinstance(request_body, dict):
        raise ShelfError("invalid_request", "the body must be a JSON object")
    return request_body


@router.get("/shelf")
@_guard
def shelf(request: Request) -> Dict[str, Any]:
    return runtime()[2].shelf(_since(request))


@router.get("/status")
@_guard
def status() -> Dict[str, Any]:
    from cao_shelf import __version__

    return {"version": __version__, "host": "hermes", **runtime()[2].status()}


@router.get("/config")
@_guard
def config_get() -> Dict[str, Any]:
    return runtime()[0].get()


@router.put("/config")
async def config_put(request: Request) -> Any:
    try:
        config, ledger, poller, _actions = runtime()
        out = config.update(_body(await request.json()))
        ledger.set_enabled(bool(out["persist_history"]))
        poller.wake()
        return out
    except ShelfError as err:
        return _fail(err)


@router.get("/profiles")
@_guard
def profiles() -> Dict[str, Any]:
    return runtime()[3].profiles()


@router.get("/sessions/{name}/history")
@_guard
def history(name: str) -> Dict[str, Any]:
    return runtime()[2].history(name)


@router.get("/terminals/{terminal_id}/prompt")
@_guard
def prompt(terminal_id: str) -> Dict[str, Any]:
    return runtime()[3].prompt(terminal_id)


@router.post("/sessions/{name}/ask")
async def ask(name: str, request: Request) -> Any:
    try:
        return runtime()[3].ask(name, _body(await request.json()))
    except ShelfError as err:
        return _fail(err)


@router.post("/terminals/{terminal_id}/answer")
async def answer(terminal_id: str, request: Request) -> Any:
    try:
        return runtime()[3].answer(terminal_id, _body(await request.json()))
    except ShelfError as err:
        return _fail(err)


@router.post("/sessions", status_code=201)
async def start(request: Request) -> Any:
    try:
        return runtime()[3].start(_body(await request.json()))
    except ShelfError as err:
        return _fail(err)


@router.post("/stop/plan")
async def stop_plan(request: Request) -> Any:
    try:
        return runtime()[3].stop_plan(_body(await request.json()))
    except ShelfError as err:
        return _fail(err)


@router.post("/stop/execute")
async def stop_execute(request: Request) -> Any:
    try:
        return runtime()[3].stop_execute(_body(await request.json()))
    except ShelfError as err:
        return _fail(err)
