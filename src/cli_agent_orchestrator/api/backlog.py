"""Scoped HTTP surfaces and lifespan integration for the manual backlog."""

import asyncio
import hashlib
import ipaddress
import json
import sqlite3
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import AsyncIterator, Callable, TypeVar, cast
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError
from starlette.routing import Mount

from cli_agent_orchestrator.security import auth
from cli_agent_orchestrator.services.backlog.models import (
    ATTEMPT_STATE_ADAPTER,
    DIGEST_ADAPTER,
    IDEMPOTENCY_ADAPTER,
    KEY_ADAPTER,
    LOCAL_OPERATOR,
    SLUG_ADAPTER,
    STATE_ADAPTER,
    Accept,
    AcceptBody,
    Add,
    Approve,
    CloseAttempt,
    ConductorBody,
    ObserveAttempt,
    ObserveSource,
    Principal,
    RegisterWorkplace,
    StartBody,
    parse_any_intent,
    parse_intent,
)
from cli_agent_orchestrator.services.backlog.refresh import (
    AttemptSettings,
    Forbidden,
    InvalidRoot,
    RefreshConflict,
    RefreshCoordinator,
    RefreshLoop,
    RegistrationConflict,
)
from cli_agent_orchestrator.services.backlog.requests import RequestConflict, canonical
from cli_agent_orchestrator.services.backlog.store import MAX_PAGE, PAGE_SIZE, NotFound
from cli_agent_orchestrator.services.backlog.wakes import WakeSettings

READ = Depends(auth.require_any_scope(auth.SCOPE_READ, auth.SCOPE_WRITE, auth.SCOPE_ADMIN))
WRITE = Depends(auth.require_any_scope(auth.SCOPE_WRITE, auth.SCOPE_ADMIN))
MAX_BODY = 32 * 1024
T = TypeVar("T")
WPATH = "/workplaces/{workplace}"
WAKE_PAGE_SIZE = 50
FORWARDED_HEADERS = {"forwarded", "x-real-ip", "x-original-forwarded-for"}


def _local_installation() -> bool:
    return not auth.is_auth_enabled() or auth.is_local_token_mode()


def _require_direct_local(request: Request) -> Principal:
    try:
        direct = (
            request.client is not None and ipaddress.ip_address(request.client.host).is_loopback
        )
        local_host = request.url.hostname in {"localhost", "127.0.0.1", "::1"}
    except ValueError:
        direct = local_host = False
    if not (direct and local_host) or any(
        key in FORWARDED_HEADERS or key.startswith("x-forwarded-") for key in request.headers
    ):
        raise HTTPException(403, "direct local backlog access required")
    return LOCAL_OPERATOR


def _operator(request: Request) -> Principal:
    if not _local_installation():
        raise HTTPException(403, "advisory local operator required")
    return _require_direct_local(request)


def _read_access(request: Request) -> None:
    if _local_installation():
        _require_direct_local(request)


def _shared_needs_you(
    coordinator: RefreshCoordinator, request: Request
) -> Callable[[], list[dict]] | None:
    """The backlog's rows for `GET /needs-you`, or None for a caller its own reads refuse."""
    try:
        _read_access(request)
    except HTTPException:
        return None
    return coordinator.shared_needs_you


def _intent_actor(request: Request) -> Principal:
    if _local_installation():
        return _require_direct_local(request)
    token = auth._extract_bearer(request.headers.get("authorization"))
    if token is None:
        raise HTTPException(401, "bearer required")
    try:
        claims = auth.verified_claims(token)
    except Exception:
        raise HTTPException(401, "invalid bearer") from None
    issuer, subject = claims.get("iss"), claims.get("sub")
    if not auth.get_authorization_servers() or not all(
        isinstance(value, str) and value and len(value) <= 1024 for value in (issuer, subject)
    ):
        raise HTTPException(403, "verified issuer and subject required")
    identity = hashlib.sha256(canonical([issuer, subject]).encode()).hexdigest()
    return Principal(identity, "authenticated", "http")


def _may_write_as(request: Request, scopes: list[str]) -> Principal | None:
    """Who a write by this reader would be recorded as, or None if it would be refused."""
    if auth.SCOPE_WRITE not in scopes and auth.SCOPE_ADMIN not in scopes:
        return None
    try:
        return _intent_actor(request)
    except HTTPException:
        return None


def _value(adapter: TypeAdapter[T], value: object) -> T:
    try:
        return adapter.validate_python(value, strict=True)
    except ValidationError:
        raise HTTPException(422, "invalid backlog input") from None


def _uuid(raw: str) -> str:
    try:
        if len(raw) == 36 and str(UUID(raw)) == raw:
            return raw
    except ValueError:
        pass
    raise HTTPException(422, "invalid item ID")


def _idempotency_key(request: Request) -> str:
    return _value(IDEMPOTENCY_ADAPTER, request.headers.get("idempotency-key"))


async def _body(request: Request) -> object:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "backlog request exceeds size limit")
        data.extend(chunk)
    try:
        return json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(422, "invalid backlog input") from None


def _model(model, data):
    try:
        return model(data)
    except ValidationError:
        raise HTTPException(422, "invalid backlog input") from None


def _call(action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except NotFound:
        raise HTTPException(404, "backlog record missing") from None
    except Forbidden as exc:
        raise HTTPException(403, str(exc)) from None
    except (RefreshConflict, RequestConflict, RegistrationConflict):
        raise HTTPException(409, "backlog conflict") from None
    except InvalidRoot:
        raise HTTPException(422, "existing absolute root directory required") from None
    except sqlite3.Error:
        raise HTTPException(503, "backlog storage unavailable") from None


def _page_number(raw: str, start: int, end: int) -> int:
    if len(raw) <= 19 and raw.isascii() and raw.isdecimal() and start <= int(raw) <= end:
        return int(raw)
    raise HTTPException(422, "invalid backlog page")


def _receipt(value: dict) -> JSONResponse:
    return JSONResponse(value, status_code=202 if value["status"] == "pending" else 200)


def _router(loop: RefreshLoop | None) -> APIRouter:
    router = APIRouter(prefix="/backlog", tags=["backlog"])

    @router.get("/status", dependencies=[READ])
    def status(request: Request, workplace: str | None = None):
        _read_access(request)
        if loop is None:
            return {"mode": "diagnostic", "reason": "tasks_required"}
        slug = _value(SLUG_ADAPTER, workplace) if workplace is not None else None
        return _call(loop.coordinator.status, slug)

    if loop is None:
        return router

    engine = loop.coordinator
    attempts = engine.attempts
    # 2c: agent principals, only with attempts effective in a local installation.
    agents = attempts is not None and attempts.agents_active
    # With attempts writable and agents off, a caller_id is refused, never recorded as yours.
    agents_off = attempts is not None and attempts.writes and not agents
    states: TypeAdapter[str] = cast(
        TypeAdapter[str], ATTEMPT_STATE_ADAPTER if attempts is not None else STATE_ADAPTER
    )

    @router.post("/workplaces", dependencies=[WRITE], status_code=201)
    async def register(request: Request):
        if agents and "caller_id" in request.query_params:
            raise HTTPException(403, "advisory local operator required")
        actor = _operator(request)
        data: RegisterWorkplace = _model(RegisterWorkplace.model_validate, await _body(request))
        result, created = await asyncio.to_thread(
            _call, engine.register, data.slug, data.root, actor
        )
        return JSONResponse(result, status_code=201 if created else 200)

    @router.get("/workplaces", dependencies=[READ])
    def workplaces(request: Request):
        _read_access(request)
        return _call(engine.workplaces)

    @router.get(WPATH, dependencies=[READ])
    def workplace_info(request: Request, workplace: str):
        _read_access(request)
        return _call(engine.workplace, _value(SLUG_ADAPTER, workplace))

    @router.get(WPATH + "/github", dependencies=[READ])
    def github(request: Request, workplace: str):
        _read_access(request)
        return _call(engine.github, _value(SLUG_ADAPTER, workplace))

    @router.get(WPATH + "/overview")
    def overview(request: Request, workplace: str, scopes: list[str] = READ):
        _read_access(request)
        slug = _value(SLUG_ADAPTER, workplace)
        return _call(engine.overview, slug, reader=_may_write_as(request, scopes))

    @router.get(WPATH + "/items", dependencies=[READ])
    def items(
        request: Request,
        workplace: str,
        key: str | None = None,
        state: str | None = None,
        after: str | None = None,
        limit: str = str(PAGE_SIZE),
    ):
        _read_access(request)
        return _call(
            engine.list_items,
            _value(SLUG_ADAPTER, workplace),
            key=_value(KEY_ADAPTER, key) if key is not None else None,
            state=_value(states, state) if state is not None else None,
            after=_value(KEY_ADAPTER, after) if after is not None else None,
            limit=_page_number(limit, 1, MAX_PAGE),
        )

    @router.get(WPATH + "/items/{item_id}", dependencies=[READ])
    def item(request: Request, workplace: str, item_id: str):
        _read_access(request)
        return _call(engine.show, _value(SLUG_ADAPTER, workplace), _uuid(item_id))

    @router.get(WPATH + "/items/{item_id}/history", dependencies=[READ])
    def history(
        request: Request,
        workplace: str,
        item_id: str,
        after: str = "0",
        limit: str = str(PAGE_SIZE),
    ):
        _read_access(request)
        return _call(
            engine.item_history,
            _value(SLUG_ADAPTER, workplace),
            _uuid(item_id),
            _page_number(after, 0, 2**63 - 1),
            _page_number(limit, 1, MAX_PAGE),
        )

    @router.post(WPATH + "/requests", dependencies=[WRITE], status_code=202)
    async def add_request(request: Request, workplace: str):
        _read_access(request)
        data = await _body(request)
        if (
            "caller_id" in request.query_params
            and isinstance(data, dict)
            and data.get("kind") == "observe_source"
            and ("facts" in data or "unchanged_since" in data)
        ):
            raise HTTPException(403, "advisory local operator required")
        intent = _model(parse_any_intent if attempts else parse_intent, data)
        if agents and "caller_id" in request.query_params:
            # Roles are enforced here, before any row: a refused kind writes nothing.
            slug = _value(SLUG_ADAPTER, workplace)
            actor = await asyncio.to_thread(
                _call, engine.agent_actor, slug, request.query_params["caller_id"], intent
            )
        elif isinstance(intent, (ObserveAttempt, CloseAttempt)):
            # Operator only. Agent paths and IdP writes wait for later parts and #1674.
            if "caller_id" in request.query_params:
                raise HTTPException(403, "advisory local operator required")
            if attempts is None or not attempts.writes:
                raise HTTPException(403, "backlog attempts are read-only here")
            actor = _operator(request)
        elif agents_off and "caller_id" in request.query_params:
            raise HTTPException(403, "backlog agent requests are off")
        elif isinstance(intent, (Approve, ObserveSource)) or (
            isinstance(intent, Add) and intent.source_key is not None
        ):
            actor = _operator(request)
        else:
            actor = _intent_actor(request)
        slug = _value(SLUG_ADAPTER, workplace)
        value = await asyncio.to_thread(
            _call,
            engine.enqueue,
            slug,
            _idempotency_key(request),
            intent,
            actor,
        )
        if value["status"] == "pending":
            loop.request(slug)
        return _receipt(value)

    @router.get(WPATH + "/requests/{request_id}", dependencies=[READ])
    def request_info(request: Request, workplace: str, request_id: str):
        _read_access(request)
        return _call(
            engine.request,
            _value(SLUG_ADAPTER, workplace),
            _value(DIGEST_ADAPTER, request_id),
        )

    @router.post(WPATH + "/items/{item_id}/accept", dependencies=[WRITE], status_code=202)
    async def accept(request: Request, workplace: str, item_id: str):
        if agents and "caller_id" in request.query_params:
            raise HTTPException(403, "advisory local operator required")
        if agents_off and "caller_id" in request.query_params:
            raise HTTPException(403, "backlog agent requests are off")
        actor = _operator(request)
        data: AcceptBody = _model(AcceptBody.model_validate, await _body(request))
        slug = _value(SLUG_ADAPTER, workplace)
        value = await asyncio.to_thread(
            _call,
            engine.enqueue,
            slug,
            _idempotency_key(request),
            Accept(item_id=_uuid(item_id), check_hash=data.check_hash),
            actor,
        )
        if value["status"] == "pending":
            loop.request(slug)
        return _receipt(value)

    @router.post(WPATH + "/refresh", dependencies=[WRITE])
    async def refresh(request: Request, workplace: str):
        if agents and "caller_id" in request.query_params:
            raise HTTPException(403, "advisory local operator required")
        _read_access(request)
        return await asyncio.to_thread(_call, engine.refresh, _value(SLUG_ADAPTER, workplace))

    if attempts is None:
        return router

    @router.get(WPATH + "/items/{item_id}/attempts", dependencies=[READ])
    def item_attempts(
        request: Request,
        workplace: str,
        item_id: str,
        after: str | None = None,
        limit: str = str(PAGE_SIZE),
    ):
        _read_access(request)
        return _call(
            engine.item_attempts,
            _value(SLUG_ADAPTER, workplace),
            _uuid(item_id),
            _value(DIGEST_ADAPTER, after) if after is not None else None,
            _page_number(limit, 1, MAX_PAGE),
        )

    @router.get(WPATH + "/attempts/{attempt_id}", dependencies=[READ])
    def attempt(request: Request, workplace: str, attempt_id: str):
        _read_access(request)
        return _call(
            engine.attempt, _value(SLUG_ADAPTER, workplace), _value(DIGEST_ADAPTER, attempt_id)
        )

    def _conductor_writer(request: Request) -> Principal:
        # Binding is the local operator's own request; agent paths wait for #1674.
        if "caller_id" in request.query_params:
            raise HTTPException(403, "advisory local operator required")
        if not attempts.writes:
            raise HTTPException(403, "backlog attempts are read-only here")
        return _operator(request)

    @router.post(WPATH + "/items/{item_id}/start", dependencies=[WRITE], status_code=201)
    async def start(request: Request, workplace: str, item_id: str):
        if not _local_installation():
            raise HTTPException(403, "agent identity unavailable")
        _require_direct_local(request)
        if not attempts.writes:
            raise HTTPException(403, "backlog attempts are read-only here")
        data: StartBody = _model(StartBody.model_validate, await _body(request))
        slug = _value(SLUG_ADAPTER, workplace)
        target = _uuid(item_id)
        key = _idempotency_key(request)
        # Advisory: it keeps the wrong agent from starting work by mistake, not impersonation.
        caller = request.query_params.get("caller_id")
        if not caller:
            raise HTTPException(403, "conductor required")
        code, value = await asyncio.to_thread(
            _call, engine.start, slug, target, key, data.expected_output, caller
        )
        if value.get("reason") == "task_refused":
            loop.request(slug)
        return JSONResponse(value, status_code=code)

    if engine.wakes is not None:
        # Slice 3: the read routes and 3c's claim, mounted only while wakes are active.

        @router.get(WPATH + "/wakes", dependencies=[READ])
        def wake_ledger(
            request: Request,
            workplace: str,
            after: str | None = None,
            limit: str = str(WAKE_PAGE_SIZE),
        ):
            _read_access(request)
            return _call(
                engine.wake_ledger,
                _value(SLUG_ADAPTER, workplace),
                _page_number(after, 0, 2**63 - 1) if after is not None else None,
                _page_number(limit, 1, MAX_PAGE),
            )

        @router.get(WPATH + "/wakes/preview", dependencies=[READ])
        def wake_preview(request: Request, workplace: str):
            _read_access(request)
            return _call(engine.wake_preview, _value(SLUG_ADAPTER, workplace))

        @router.post(WPATH + "/wakes/claim", dependencies=[WRITE])
        def wake_claim(request: Request, workplace: str):
            # The guards of `start`. A caller that isn't the bound conductor gets an empty answer.
            if not _local_installation():
                raise HTTPException(403, "agent identity unavailable")
            _require_direct_local(request)
            slug = _value(SLUG_ADAPTER, workplace)
            try:
                key = _idempotency_key(request)
            except HTTPException:
                raise HTTPException(400, "valid Idempotency-Key required") from None
            return engine.wake_claim(slug, key, request.query_params.get("caller_id", ""))

        if engine.wakes.sends:
            # 3b. Without messages there is nothing to take back, so there is no route.

            @router.post(WPATH + "/wakes/withdraw", dependencies=[WRITE])
            def wake_withdraw(request: Request, workplace: str):
                if "caller_id" in request.query_params:
                    raise HTTPException(403, "advisory local operator required")
                _operator(request)
                return _call(engine.wake_withdraw, _value(SLUG_ADAPTER, workplace))

        @router.get(WPATH + "/needs-you", dependencies=[READ])
        def needs_you(request: Request, workplace: str, user_holds: bool = False):
            if user_holds:
                if "caller_id" in request.query_params:
                    raise HTTPException(403, "advisory local operator required")
                _operator(request)
            else:
                _read_access(request)
            return _call(engine.needs_you, _value(SLUG_ADAPTER, workplace), user_holds=user_holds)

    @router.get(WPATH + "/conductor", dependencies=[READ])
    def conductor_info(request: Request, workplace: str):
        _read_access(request)
        return _call(engine.conductor, _value(SLUG_ADAPTER, workplace))

    @router.get(WPATH + "/conductor/candidates", dependencies=[READ])
    def conductor_candidates(request: Request, workplace: str):
        # It shows lineage no other route exposes, so it takes the binding's own guard.
        if "caller_id" in request.query_params:
            raise HTTPException(403, "advisory local operator required")
        _operator(request)
        return _call(engine.candidates, _value(SLUG_ADAPTER, workplace))

    @router.put(WPATH + "/conductor", dependencies=[WRITE], status_code=202)
    async def conductor_bind(request: Request, workplace: str):
        _conductor_writer(request)
        data: ConductorBody = _model(ConductorBody.model_validate, await _body(request))
        slug = _value(SLUG_ADAPTER, workplace)
        code, value = await asyncio.to_thread(
            _call, engine.bind, slug, _idempotency_key(request), data
        )
        if code == 409:
            return JSONResponse(value, status_code=409)
        if value["status"] == "pending":
            loop.request(slug)
        return _receipt(value)

    @router.delete(WPATH + "/conductor", dependencies=[WRITE], status_code=202)
    async def conductor_clear(request: Request, workplace: str):
        _conductor_writer(request)
        slug = _value(SLUG_ADAPTER, workplace)
        value = await asyncio.to_thread(_call, engine.clear, slug, _idempotency_key(request))
        if value["status"] == "pending":
            loop.request(slug)
        return _receipt(value)

    return router


@asynccontextmanager
async def serve(
    mode: str,
    app: FastAPI,
    database: Path,
    attempts: AttemptSettings | None = None,
    wake: WakeSettings | None = None,
) -> AsyncIterator[None]:
    loop = (
        RefreshLoop(RefreshCoordinator(database, attempts, wake)) if mode == "effective" else None
    )
    before = tuple(app.router.routes)
    lifespan = app.router.lifespan_context
    app.include_router(_router(loop))
    # include_router also wraps the app's lifespan. Undo that, or every start nests it deeper.
    app.router.lifespan_context = lifespan
    added = tuple(app.router.routes[len(before) :])
    # A wheel's root static mount matches every path. Keep feature routes ahead of it.
    mount = next(
        (
            index
            for index, route in enumerate(before)
            if isinstance(route, Mount) and route.path in ("", "/")
        ),
        len(before),
    )
    app.router.routes[mount:] = [*added, *before[mount:]]
    app.openapi_schema = None
    job = asyncio.create_task(loop.run()) if loop is not None else None
    if loop is not None and loop.coordinator.wakes is not None:
        if loop.coordinator.wakes.needs_you_feed:
            # On the app, so that `GET /needs-you` lists only the backlog of the app that answers.
            app.state.backlog_needs_you = partial(_shared_needs_you, loop.coordinator)
    try:
        yield
    finally:
        app.state.backlog_needs_you = None
        for route in added:
            app.router.routes.remove(route)
        app.openapi_schema = None
        if loop is not None and job is not None:
            loop.stop()
            await job
