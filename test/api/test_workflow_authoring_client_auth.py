"""Credential forwarding across PR699 workflow authoring and execution clients."""

from __future__ import annotations

import ast
import asyncio
import inspect
import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from test.conftest import mint_test_token
from test.test_bearer_call_site_census import (
    READER_ALIAS_SOURCES,
    _hop_partial,
    _is_to_thread_callee,
    _requests_call_view,
    _to_thread_aliases,
    alias_source,
)
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import jwt
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cli_agent_orchestrator.api import main as api_main
from cli_agent_orchestrator.api.main import app
from cli_agent_orchestrator.cli.commands import workflow as cli_workflow
from cli_agent_orchestrator.mcp_server import server as mcp_server
from cli_agent_orchestrator.models.workflow import ScriptSpec, ScriptValidationResult
from cli_agent_orchestrator.security import auth as auth_module
from cli_agent_orchestrator.services import (
    approval_store,
    script_lint,
    script_runner,
    workflow_spec_service,
)

SOURCE = 'def main():\n    return {"ok": True}\n'
PLAN_ID = "plan-v1:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
INVALID_TOKEN = "credential-forwarding-invalid-sentinel"


@pytest.fixture(autouse=True)
def auth_fixture_compatibility(monkeypatch):
    """Adapt newer shared fixtures without leaking attributes beyond each test."""
    # The shared fixture names ``reset_jwks_cache`` but this pinned PR head
    # exposes the same reset only as ``get_jwks_cache().clear()``.
    if not hasattr(auth_module, "reset_jwks_cache"):
        monkeypatch.setattr(
            auth_module,
            "reset_jwks_cache",
            auth_module.get_jwks_cache().clear,
            raising=False,
        )
    # ``mock_jwks`` patches the legacy requests seam; this head uses
    # PyJWKClient, which ``jwks_boundary`` replaces below.
    if not hasattr(auth_module, "requests"):
        monkeypatch.setattr(
            auth_module,
            "requests",
            SimpleNamespace(get=None),
            raising=False,
        )


def _mcp_tool(name: str):
    tool = getattr(mcp_server, name)
    return getattr(tool, "fn", tool)


@dataclass
class _RequestAdapter:
    client: TestClient
    seen_headers: list[dict[str, str] | None]
    server_auth_env: dict[str, str] | None = None

    @staticmethod
    def _path(url: str) -> str:
        parsed = urlsplit(url)
        return parsed.path or "/"

    @contextmanager
    def _server_environment(self):
        if self.server_auth_env is None:
            yield
            return
        with patch.dict(os.environ, self.server_auth_env):
            yield

    def get(self, url: str, **kwargs: Any):
        headers = kwargs.get("headers")
        self.seen_headers.append(headers)
        with self._server_environment():
            return self.client.get(self._path(url), headers=headers)

    def post(self, url: str, json: Any = None, **kwargs: Any):
        headers = kwargs.get("headers")
        self.seen_headers.append(headers)
        with self._server_environment():
            return self.client.post(self._path(url), headers=headers, json=json)

    def put(self, url: str, json: Any = None, **kwargs: Any):
        headers = kwargs.get("headers")
        self.seen_headers.append(headers)
        with self._server_environment():
            return self.client.put(self._path(url), headers=headers, json=json)

    def delete(self, url: str, **kwargs: Any):
        headers = kwargs.get("headers")
        self.seen_headers.append(headers)
        with self._server_environment():
            return self.client.delete(self._path(url), headers=headers)


@pytest.fixture
def client_boundary(monkeypatch):
    """Route both real clients into FastAPI while stubbing only persistence/lint work."""
    spec = ScriptSpec(
        name="wf",
        path="/specs/wf.py",
        source=SOURCE,
        content_hash="sha256:test",
    )
    monkeypatch.setattr(workflow_spec_service, "create_workflow", lambda name, source: spec)
    monkeypatch.setattr(
        workflow_spec_service,
        "update_workflow",
        lambda name, source, expected_hash: spec,
    )
    monkeypatch.setattr(workflow_spec_service, "get_workflow", lambda name: spec)
    # ``GET /workflows/{name}`` builds its body with ``get_workflow_document`` (which adds the
    # YAML-only fields). For a Python spec that body is ``spec.model_dump()``, as before.
    monkeypatch.setattr(
        workflow_spec_service, "get_workflow_document", lambda name: spec.model_dump()
    )
    monkeypatch.setattr(workflow_spec_service, "_safe_spec_path", lambda path: path)
    monkeypatch.setattr(workflow_spec_service, "delete_workflow", lambda name: None)
    monkeypatch.setattr(
        script_lint,
        "lint_script",
        lambda source, path: ScriptValidationResult(status="pass", findings=[]),
    )
    monkeypatch.setattr(
        approval_store,
        "get_approval",
        lambda plan_id: approval_store.PlanApproval(
            plan_id=plan_id,
            approved_at="2026-09-16T00:00:00Z",
            approved_by="tester",
        ),
    )

    adapter = _RequestAdapter(
        TestClient(app, base_url="http://localhost"),
        [],
    )
    monkeypatch.setattr(mcp_server.requests, "get", adapter.get)
    monkeypatch.setattr(mcp_server.requests, "post", adapter.post)
    monkeypatch.setattr(mcp_server.requests, "put", adapter.put)
    monkeypatch.setattr(cli_workflow.api_http.requests, "get", adapter.get)
    monkeypatch.setattr(cli_workflow.api_http.requests, "post", adapter.post)
    monkeypatch.setattr(cli_workflow.api_http.requests, "put", adapter.put)
    monkeypatch.setattr(cli_workflow.api_http.requests, "delete", adapter.delete)
    return adapter


@pytest.fixture
def source_file(tmp_path):
    path = tmp_path / "workflow.py"
    path.write_text(SOURCE)
    return path


@pytest.fixture
def jwks_boundary(mock_jwks, rsa_keys, monkeypatch):
    """Use the shared JWKS fixture, adapted to this head's PyJWKClient implementation."""
    public_key = jwt.PyJWK.from_dict(rsa_keys[1].as_dict())

    class _PyJWKClient:
        def __init__(self, uri: str):
            self.uri = uri

        def get_jwk_set(self):
            return {"keys": [rsa_keys[1].as_dict()]}

        def get_signing_key_from_jwt(self, token: str):
            jwt.get_unverified_header(token)
            return public_key

    monkeypatch.setattr(auth_module, "PyJWKClient", _PyJWKClient)


def _set_token(monkeypatch, rsa_keys, scopes: str) -> str:
    token = mint_test_token(rsa_keys[0], scopes=scopes)
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", token)
    return token


def _split_client_from_authenticated_server(client_boundary, monkeypatch) -> None:
    """Keep server auth on only while the in-process request crosses its boundary."""
    client_boundary.server_auth_env = {
        key: os.environ[key]
        for key in (
            "AUTH0_DOMAIN",
            "AUTH0_AUDIENCE",
            "CAO_AUTH_JWKS_URI",
            "CAO_AUTH_AUDIENCE",
            "CAO_AUTH_ISSUER",
        )
        if key in os.environ
    }
    monkeypatch.delenv("AUTH0_DOMAIN", raising=False)
    monkeypatch.delenv("CAO_AUTH_JWKS_URI", raising=False)
    assert auth_module.is_auth_enabled() is False


def _assert_secret_absent(secret: str, *values: object) -> None:
    combined = "\n".join(str(value) for value in values)
    assert secret not in combined


def test_valid_tokens_cross_all_authoring_client_boundaries(
    auth_enabled_env,
    jwks_boundary,
    rsa_keys,
    client_boundary,
    source_file,
    monkeypatch,
):
    """Each named client reaches its real route with the minimum accepted scope."""
    _split_client_from_authenticated_server(client_boundary, monkeypatch)
    read_token = _set_token(monkeypatch, rsa_keys, "cao:read")
    assert auth_module.get_local_bearer() == read_token
    got = asyncio.run(_mcp_tool("workflow_get")(name="wf"))
    validated = asyncio.run(_mcp_tool("workflow_validate")(source=SOURCE))
    assert got["ok"] is True
    assert validated["ok"] is True

    write_token = _set_token(monkeypatch, rsa_keys, "cao:write")
    created = asyncio.run(_mcp_tool("workflow_create")(name="wf", source=SOURCE))
    updated = asyncio.run(
        _mcp_tool("workflow_update")(
            name="wf",
            source=SOURCE,
            expected_hash="sha256:test",
        )
    )
    runner = CliRunner()
    cli_created = runner.invoke(
        cli_workflow.workflow,
        ["create", "wf", "--from-file", str(source_file)],
    )
    cli_updated = runner.invoke(
        cli_workflow.workflow,
        [
            "update",
            "wf",
            "--from-file",
            str(source_file),
            "--expected-hash",
            "sha256:test",
        ],
    )
    cli_got = runner.invoke(cli_workflow.workflow, ["get", "wf"])
    cli_validated = runner.invoke(
        cli_workflow.workflow,
        ["validate", str(source_file)],
    )
    assert created["ok"] is True
    assert updated["ok"] is True
    assert cli_created.exit_code == 0, cli_created.output
    assert cli_updated.exit_code == 0, cli_updated.output
    assert cli_got.exit_code == 0, cli_got.output
    assert cli_validated.exit_code == 0, cli_validated.output

    admin_token = _set_token(monkeypatch, rsa_keys, "cao:admin")
    approved = runner.invoke(cli_workflow.workflow, ["approve", PLAN_ID])
    deleted = runner.invoke(cli_workflow.workflow, ["delete", "wf", "--yes"])
    assert approved.exit_code == 0, approved.output
    assert deleted.exit_code == 0, deleted.output

    expected = [
        f"Bearer {read_token}",
        f"Bearer {read_token}",
        f"Bearer {write_token}",
        f"Bearer {write_token}",
        f"Bearer {write_token}",
        f"Bearer {write_token}",
        f"Bearer {write_token}",
        f"Bearer {write_token}",
        f"Bearer {admin_token}",
        f"Bearer {admin_token}",
    ]
    assert [headers["Authorization"] for headers in client_boundary.seen_headers] == expected
    _assert_secret_absent(
        read_token,
        got,
        validated,
        created,
        updated,
        cli_created.output,
        cli_updated.output,
        cli_got.output,
        cli_validated.output,
        approved.output,
        deleted.output,
    )
    _assert_secret_absent(
        write_token,
        got,
        validated,
        created,
        updated,
        cli_created.output,
        cli_updated.output,
        approved.output,
    )
    _assert_secret_absent(admin_token, approved.output, deleted.output)


def test_local_token_crosses_cli_and_mcp_run_and_start_boundaries(monkeypatch):
    token = "run-client-local-token"
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", token)
    calls: list[tuple[str, dict[str, str] | None, float]] = []

    def _post(url: str, **kwargs: Any):
        calls.append((url, kwargs.get("headers"), kwargs["timeout"]))
        if url.endswith("/workflows/runs:submit"):
            return SimpleNamespace(
                status_code=202,
                json=lambda: {
                    "run_id": "run-1",
                    "state": "running",
                    "links": {"status": "/workflows/runs/run-1"},
                },
            )
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"run_id": "run-1", "state": "completed", "steps": []},
        )

    monkeypatch.setattr(mcp_server.requests, "post", _post)

    def _get(url: str, **kwargs: Any):
        calls.append((url, kwargs.get("headers"), kwargs["timeout"]))
        if url.endswith("/plan"):
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "run_id": "run-1",
                    "plan_id": PLAN_ID,
                    "approved": True,
                },
            )
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"run_id": "run-1", "state": "completed", "steps": []},
        )

    monkeypatch.setattr(cli_workflow.api_http.requests, "get", _get)
    monkeypatch.setattr(mcp_server.requests, "get", _get)

    mcp_run = asyncio.run(_mcp_tool("workflow_run")(name_or_path="wf"))
    mcp_start = asyncio.run(_mcp_tool("workflow_start")(name_or_path="wf"))
    mcp_plan = asyncio.run(_mcp_tool("workflow_plan_approval")(run_id="run-1"))
    runner = CliRunner()
    cli_run = runner.invoke(cli_workflow.workflow, ["run", "wf", "--wait"])
    cli_start = runner.invoke(cli_workflow.workflow, ["run", "wf", "--detach"])
    cli_follow = runner.invoke(cli_workflow.workflow, ["run", "wf"])
    cli_follow_json = runner.invoke(cli_workflow.workflow, ["run", "wf", "--json"])

    assert mcp_run["ok"] is True
    assert mcp_start["ok"] is True
    assert mcp_plan["ok"] is True
    assert cli_run.exit_code == 0, cli_run.output
    assert cli_start.exit_code == 0, cli_start.output
    assert cli_follow.exit_code == 0, cli_follow.output
    assert cli_follow_json.exit_code == 0, cli_follow_json.output
    assert [headers for _, headers, _ in calls] == [{"Authorization": f"Bearer {token}"}] * 9
    assert calls[0][2] == cli_workflow.WORKFLOW_RUN_REQUEST_TIMEOUT
    assert calls[3][2] == cli_workflow.WORKFLOW_RUN_REQUEST_TIMEOUT


def _registered_workflow_mcp_names() -> set[str]:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    return {tool.name for tool in tools if tool.name.startswith("workflow_")}


def _contains_auth_derivation(node: ast.AST, derived_names: set[str]) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in derived_names:
            return True
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        if isinstance(func, ast.Name) and func.id == "_auth_headers":
            return True
        if isinstance(func, ast.Attribute) and func.attr in {"_auth_headers", "auth_headers_for"}:
            return True
    return False


def _request_auth_failures(
    module: object, roots: set[str] | None = None
) -> tuple[list[str], list[str]]:
    """``_request_auth_failures_in_source`` over a module's source."""
    return _request_auth_failures_in_source(inspect.getsource(module), roots)


def _request_auth_failures_in_source(
    source: str, roots: set[str] | None = None
) -> tuple[list[str], list[str]]:
    """Audit direct requests hops in reachable functions.

    This fails closed for direct ``requests`` calls in the scanned module,
    including imported aliases and module-level helpers passed by name. A hop
    handed to a worker thread counts too: ``asyncio.to_thread(requests.get, url,
    headers=...)`` (``to_thread`` as an attribute of anything, by name, or under an alias imported
    at module level from ``asyncio`` or ``asyncio.threads``, see ``_to_thread_aliases``) or the
    same through server.py's ``_long_to_thread`` is recorded, and its ``headers=`` keyword is
    checked like a direct call's.
    A request is also read through the bearer census's ``_requests_call_view``, so the shapes
    the census, the scope guard, the launch guard (through ``_call_through_a_hop``, which the
    view is built on) and the create-timeout scanner read are read here too: a
    ``functools.partial(requests.<verb>, ...)`` (``partial`` bare or as ``functools.partial``),
    standing alone or handed to ``to_thread``, ``_long_to_thread`` or ``loop.run_in_executor``,
    and a bare ``run_in_executor(executor, requests.<verb>, ...)``. The keywords checked are the
    request's own: those bound in the partial, with any the hop passes replacing them.
    A verb bound to a name first, a partial of a partial, and a partial of an aliased or
    imported verb (``import requests as X``, ``from requests import get``) are not recognised
    through the view; the direct and threaded forms of aliases and imported verbs still are.
    HTTP helpers from other modules (for example ``mcp_utils.get_json``) remain
    outside this AST scan and are pinned by the executed client tests instead.
    Parameters named ``auth_headers`` are trusted without inspecting their call
    sites, and module-level ``requests.Session`` instances and their method calls
    are not scanned. The taint analysis is flow-insensitive, so reassigned or
    conditional header values are not distinguished, and function-local
    ``import requests as X`` aliases are not resolved.
    """
    tree = ast.parse(source)
    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    request_modules = {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "requests"
    }
    request_functions = {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "requests"
        for alias in node.names
    }
    # What ``to_thread`` goes by (server.py's ``_long_to_thread``, for the dedicated long-call pool,
    # and the import aliases ``_to_thread_aliases`` finds) comes from the census, as it does for
    # every reader; ``_is_to_thread_callee`` is its one definition of a ``to_thread`` callee.
    to_thread_names = _to_thread_aliases(tree)
    reachable = set(functions) if roots is None else set(roots)
    missing_roots = reachable - functions.keys()
    assert not missing_roots, (
        "registered workflow tools have no matching top-level definition: "
        f"{sorted(missing_roots)}"
    )
    pending = list(reachable)
    while pending:
        node = functions[pending.pop()]
        referenced_functions = {
            child.id
            for child in ast.walk(node)
            if isinstance(child, ast.Name) and child.id in functions
        }
        for function_name in referenced_functions - reachable:
            reachable.add(function_name)
            pending.append(function_name)

    failures: list[str] = []
    inspected_calls: list[str] = []
    for name in sorted(reachable):
        node = functions[name]
        derived_names = {
            arg.arg for arg in (*node.args.args, *node.args.kwonlyargs) if arg.arg == "auth_headers"
        }
        for child in ast.walk(node):
            if isinstance(child, (ast.Assign, ast.AnnAssign)):
                value = child.value
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                if value is not None and _contains_auth_derivation(value, derived_names):
                    derived_names.update(
                        target.id for target in targets if isinstance(target, ast.Name)
                    )
        calls = [child for child in ast.walk(node) if isinstance(child, ast.Call)]
        # ``to_thread(partial(requests.get, ...))`` holds two calls that each view as the request:
        # the hop, with the partial's keywords and the hop's together, and the partial inside it,
        # with only its own. The hop is the request, and counts once.
        taken = {
            id(inner)
            for inner in (_hop_partial(call, to_thread_names) for call in calls)
            if inner is not None
        }
        for call in calls:
            if id(call) in taken:
                continue
            view = _requests_call_view(call, to_thread_names)
            func = call.func
            is_module_call = (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in request_modules
            )
            is_imported_call = isinstance(func, ast.Name) and func.id in request_functions
            is_to_thread = _is_to_thread_callee(func, to_thread_names)
            first_arg = call.args[0] if call.args else None
            is_threaded_call = (
                is_to_thread
                and first_arg is not None
                and (
                    (
                        isinstance(first_arg, ast.Attribute)
                        and isinstance(first_arg.value, ast.Name)
                        and first_arg.value.id in request_modules
                    )
                    or (isinstance(first_arg, ast.Name) and first_arg.id in request_functions)
                )
            )
            if not (is_module_call or is_imported_call or is_threaded_call or view is not None):
                continue
            inspected_calls.append(f"{name}:{call.lineno}")
            keywords = (view if view is not None else call).keywords
            headers = next((kw.value for kw in keywords if kw.arg == "headers"), None)
            if headers is None or not _contains_auth_derivation(headers, derived_names):
                failures.append(f"{name}:{call.lineno}")
    return failures, inspected_calls


def test_every_registered_workflow_mcp_http_hop_forwards_auth():
    """Registered tools authenticate every direct requests hop in this module."""
    failures, inspected = _request_auth_failures(mcp_server, _registered_workflow_mcp_names())
    assert inspected
    assert len(inspected) >= 17
    assert failures == []


def test_every_workflow_cli_http_hop_forwards_auth():
    """CLI workflow functions authenticate every direct requests hop in this module."""
    failures, inspected = _request_auth_failures(cli_workflow)
    assert inspected == []
    assert failures == []
    tree = ast.parse(inspect.getsource(cli_workflow))
    assert not any(
        isinstance(n, ast.Import)
        and any(a.name == "requests" for a in n.names)
        or isinstance(n, ast.ImportFrom)
        and n.module == "requests"
        for n in tree.body
    )
    assert not any(isinstance(n, ast.FunctionDef) and n.name == "_auth_headers" for n in tree.body)
    assert not any(
        isinstance(n, ast.Call) and ast.unparse(n.func).startswith("api_http.requests.")
        for n in ast.walk(tree)
    )
    calls = [
        call
        for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "api_http"
        and call.func.attr in {"get", "post", "put", "delete"}
    ]
    assert len(calls) >= 21
    # The shared transport attaches auth; callers must not derive a second header.
    derived = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            if _contains_auth_derivation(node.value, derived):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                derived.update(n.id for n in targets if isinstance(n, ast.Name))
    for call in calls:
        headers = next((kw.value for kw in call.keywords if kw.arg == "headers"), None)
        assert headers is None or not _contains_auth_derivation(headers, derived)


@pytest.mark.parametrize(
    "args",
    [
        ["list"],
        ["status", "run-1"],
        ["status"],
        ["runs"],
        ["wait", "run-1"],
        ["result", "run-1"],
        ["resume", "run-1"],
        ["step", "run-1", "step-1"],
        ["cancel", "run-1"],
        ["events", "run-1", "--no-follow"],
    ],
)
def test_remaining_workflow_cli_verbs_forward_auth(monkeypatch, args):
    token = "remaining-cli-token"
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", token)
    seen: list[dict[str, str] | None] = []

    def _response(url: str, **kwargs: Any):
        seen.append(kwargs.get("headers"))
        if url.endswith("/workflows"):
            body = []
        elif url.endswith("/workflows/runs"):
            body = [{"run_id": "run-1", "state": "completed"}]
        elif url.endswith("/result") or url.endswith("/resume"):
            body = {"run_id": "run-1", "state": "completed", "steps": []}
        elif "/steps/" in url:
            body = {"run_id": "run-1", "step_id": "step-1", "error": None}
        elif url.endswith("/events"):
            body = []
        else:
            body = {"run_id": "run-1", "state": "completed"}
        return SimpleNamespace(status_code=200, json=lambda: body)

    monkeypatch.setattr(cli_workflow.api_http.requests, "get", _response)
    monkeypatch.setattr(cli_workflow.api_http.requests, "post", _response)

    result = CliRunner().invoke(cli_workflow.workflow, args)

    assert result.exit_code == 0, result.output
    assert seen
    assert seen == [{"Authorization": f"Bearer {token}"}] * len(seen)


def test_mcp_run_authenticates_terminal_root_lookup_and_first_post(
    auth_enabled_env,
    jwks_boundary,
    rsa_keys,
    client_boundary,
    monkeypatch,
    tmp_path,
):
    _split_client_from_authenticated_server(client_boundary, monkeypatch)
    token = _set_token(monkeypatch, rsa_keys, "cao:write")
    monkeypatch.setenv("CAO_TERMINAL_ID", "abcd1234")
    monkeypatch.setattr(
        api_main.terminal_service, "get_working_directory", lambda tid: str(tmp_path)
    )

    async def _run(spec, inputs, run_id, caller_id=None, *, working_directory=None):
        assert working_directory == str(tmp_path)
        # The MCP tool names its terminal; the route forwards it (delegation ceiling).
        assert caller_id == os.environ["CAO_TERMINAL_ID"]
        return SimpleNamespace(
            model_dump=lambda: {
                "run_id": run_id,
                "state": "completed",
                "steps": [],
            }
        )

    monkeypatch.setattr(script_runner, "run_script_workflow", _run)
    monkeypatch.setattr(
        api_main.terminal_service,
        "get_terminal",
        lambda tid: {
            "id": tid,
            "name": "tester",
            "agent_profile": "tester",
            "provider": "codex",
            "session_name": "cao-test",
            "allowed_tools": ["*"],
        },
    )

    result = asyncio.run(_mcp_tool("workflow_run")(name_or_path="wf"))

    assert result["ok"] is True
    assert len(client_boundary.seen_headers) >= 2
    assert all(
        headers == {"Authorization": f"Bearer {token}"} for headers in client_boundary.seen_headers
    )


def test_auth_off_sends_no_header_and_both_client_types_still_work(
    client_boundary,
    source_file,
    monkeypatch,
):
    monkeypatch.delenv("AUTH0_DOMAIN", raising=False)
    monkeypatch.delenv("CAO_AUTH_JWKS_URI", raising=False)
    monkeypatch.delenv("CAO_AUTH_LOCAL_TOKEN", raising=False)
    assert auth_module.is_auth_enabled() is False
    assert auth_module.get_local_bearer() is None

    mcp_results = [
        asyncio.run(_mcp_tool("workflow_get")(name="wf")),
        asyncio.run(_mcp_tool("workflow_validate")(source=SOURCE)),
        asyncio.run(_mcp_tool("workflow_create")(name="wf", source=SOURCE)),
        asyncio.run(
            _mcp_tool("workflow_update")(
                name="wf",
                source=SOURCE,
                expected_hash="sha256:test",
            )
        ),
    ]
    runner = CliRunner()
    cli_results = [
        runner.invoke(
            cli_workflow.workflow,
            ["create", "wf", "--from-file", str(source_file)],
        ),
        runner.invoke(
            cli_workflow.workflow,
            [
                "update",
                "wf",
                "--from-file",
                str(source_file),
                "--expected-hash",
                "sha256:test",
            ],
        ),
        runner.invoke(cli_workflow.workflow, ["approve", PLAN_ID]),
    ]

    assert all(result["ok"] is True for result in mcp_results)
    assert all(result.exit_code == 0 for result in cli_results)
    assert client_boundary.seen_headers == [None] * 7


@pytest.mark.parametrize("as_json", [False, True], ids=["plain", "json"])
def test_missing_token_401_is_actionable_without_becoming_unreachable(
    auth_enabled_env,
    jwks_boundary,
    client_boundary,
    source_file,
    monkeypatch,
    as_json,
):
    monkeypatch.delenv("CAO_AUTH_LOCAL_TOKEN", raising=False)

    mcp_result = asyncio.run(_mcp_tool("workflow_validate")(source=SOURCE))
    cli_result = CliRunner().invoke(
        cli_workflow.workflow,
        ["create", "wf", "--from-file", str(source_file)] + (["--json"] if as_json else []),
    )

    assert mcp_result["ok"] is False
    assert mcp_result["class"] != "unreachable"
    assert "CAO_AUTH_LOCAL_TOKEN" in mcp_result["error"]
    assert cli_result.exit_code == 1
    assert "CAO_AUTH_LOCAL_TOKEN" in cli_result.output
    assert "unreachable" not in cli_result.output.lower()
    assert "could not reach" not in cli_result.output.lower()
    if as_json:
        import json

        assert json.loads(cli_result.output)["class"] == "auth_not_configured"
    assert client_boundary.seen_headers == [None, None]


def test_invalid_token_401_is_distinct_and_never_discloses_the_token(
    auth_enabled_env,
    jwks_boundary,
    client_boundary,
    source_file,
    monkeypatch,
    caplog,
):
    _split_client_from_authenticated_server(client_boundary, monkeypatch)
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", INVALID_TOKEN)
    assert auth_module.get_local_bearer() == INVALID_TOKEN
    caplog.set_level(logging.DEBUG)

    mcp_result = asyncio.run(_mcp_tool("workflow_validate")(source=SOURCE))
    cli_result = CliRunner().invoke(
        cli_workflow.workflow,
        ["create", "wf", "--from-file", str(source_file)],
    )

    assert mcp_result["ok"] is False
    assert mcp_result["class"] != "unreachable"
    assert "rejected" in mcp_result["error"].lower()
    assert "requires authentication; configure" not in mcp_result["error"].lower()
    assert cli_result.exit_code == 1
    assert "rejected" in cli_result.output.lower()
    assert "requires authentication; configure" not in cli_result.output.lower()
    _assert_secret_absent(
        INVALID_TOKEN,
        mcp_result,
        cli_result.output,
        cli_result.stderr,
        cli_result.exception,
        caplog.text,
    )


def test_valid_read_token_gets_403_from_write_clients(
    auth_enabled_env,
    jwks_boundary,
    rsa_keys,
    client_boundary,
    source_file,
    monkeypatch,
):
    token = _set_token(monkeypatch, rsa_keys, "cao:read")

    mcp_result = asyncio.run(_mcp_tool("workflow_create")(name="wf", source=SOURCE))
    cli_result = CliRunner().invoke(
        cli_workflow.workflow,
        [
            "update",
            "wf",
            "--from-file",
            str(source_file),
            "--expected-hash",
            "sha256:test",
        ],
    )

    assert mcp_result["ok"] is False
    assert mcp_result["class"] == "error"
    assert "forbidden" in mcp_result["error"].lower()
    assert "cao:write" in mcp_result["error"]
    assert cli_result.exit_code == 1
    assert "forbidden" in cli_result.output.lower()
    assert "cao:write" in cli_result.output
    assert "unreachable" not in cli_result.output.lower()
    _assert_secret_absent(token, mcp_result, cli_result.output, cli_result.exception)


def test_valid_write_token_gets_403_from_admin_only_approval(
    auth_enabled_env,
    jwks_boundary,
    rsa_keys,
    client_boundary,
    monkeypatch,
):
    token = _set_token(monkeypatch, rsa_keys, "cao:write")

    result = CliRunner().invoke(cli_workflow.workflow, ["approve", PLAN_ID])

    assert result.exit_code == 1
    assert "cao:admin" in result.output
    assert "unreachable" not in result.output.lower()
    _assert_secret_absent(token, result.output, result.stderr, result.exception)


def test_cli_missing_auth_precedes_every_transport_failure_handler():
    tree = ast.parse(inspect.getsource(cli_workflow))
    checked = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        handlers = [ast.unparse(h.type) if h.type else "" for h in node.handlers]
        broad = "api_http.exceptions.RequestException"
        if broad in handlers:
            checked += 1
            assert "api_http.AuthNotConfiguredError" in handlers
            assert handlers.index("api_http.AuthNotConfiguredError") < handlers.index(broad)
    assert checked >= 21


# The request in the shapes a thread hop gives it. ``_request_auth_failures_in_source`` reads each
# through the census's view (``functools.partial`` and ``run_in_executor`` included), so each is
# checked here: a request that sends no bearer is a failure, and one that sends it is not.
_AUTH_PRELUDE = "import asyncio\nimport functools\nfrom functools import partial\nimport requests\n"
_AUTH_HOPS = {
    "to_thread": "await asyncio.to_thread({p})",
    "long_to_thread": "await _long_to_thread({p})",
    "run_in_executor": "await loop.run_in_executor(None, {p})",
    "standing_alone": "job = {p}",
}
_AUTH_SPELLINGS = ("functools.partial", "partial")


def _auth_snippet(call: str) -> tuple[list[str], list[str]]:
    """(failures, inspected) for one statement, which is on line 6 of a snippet module."""
    source = f"{_AUTH_PRELUDE}async def tool(loop, url):\n    {call}\n"
    return _request_auth_failures_in_source(source)


@pytest.mark.parametrize("spelling", _AUTH_SPELLINGS)
@pytest.mark.parametrize("shape", _AUTH_HOPS)
def test_a_partial_request_with_no_bearer_is_inspected_once_and_fails(shape: str, spelling: str):
    for arguments in ("url, timeout=5", "url, headers={'X-Other': '1'}"):
        call = _AUTH_HOPS[shape].format(p=f"{spelling}(requests.get, {arguments})")
        failures, inspected = _auth_snippet(call)
        assert inspected == ["tool:6"], (call, inspected)
        assert failures == ["tool:6"], (call, failures)


@pytest.mark.parametrize("spelling", _AUTH_SPELLINGS)
@pytest.mark.parametrize("shape", _AUTH_HOPS)
def test_a_partial_request_with_the_bearer_passes(shape: str, spelling: str):
    call = _AUTH_HOPS[shape].format(
        p=f"{spelling}(requests.get, url, headers=_auth_headers(), timeout=5)"
    )
    assert _auth_snippet(call) == ([], ["tool:6"])


def test_a_bare_run_in_executor_request_has_no_way_to_send_a_bearer():
    """``run_in_executor`` takes no keywords, so a bare ``requests.get`` there has no headers."""
    call = "await loop.run_in_executor(None, requests.get, url)"
    assert _auth_snippet(call) == (["tool:6"], ["tool:6"])


@pytest.mark.parametrize("hop", ["asyncio.to_thread", "_long_to_thread"])
def test_the_keywords_a_hop_passes_replace_the_ones_a_partial_binds_for_auth(hop: str):
    """The bearer counts only if it is in the headers that are sent."""

    def call(partial_headers: str, hop_headers: str) -> str:
        return (
            f"await {hop}(partial(requests.get, url, headers={partial_headers}), "
            f"headers={hop_headers})"
        )

    # A good header bound in the partial, replaced by none: nothing is sent.
    assert _auth_snippet(call("_auth_headers()", "None"))[0] == ["tool:6"]
    # And the reverse: a bad one bound in the partial, replaced by a good one.
    assert _auth_snippet(call("{'X-Other': '1'}", "_auth_headers()"))[0] == []
    # Headers the partial does not bind can come from the hop.
    hop_only = f"await {hop}(partial(requests.get, url), headers=_auth_headers())"
    assert _auth_snippet(hop_only) == ([], ["tool:6"])


def test_a_partial_that_is_not_a_request_is_not_inspected():
    call = "await asyncio.to_thread(partial(send, url, headers=None))"
    assert _auth_snippet(call) == ([], [])
    assert _auth_snippet("await asyncio.to_thread(partial(requests.Session))") == ([], [])


_ALIASED_PRELUDE = (
    "import requests\nfrom functools import partial\nfrom asyncio import to_thread as tt\n"
)


def _aliased_snippet(call: str) -> tuple[list[str], list[str]]:
    """(failures, inspected) for one statement, which is on line 5 of a snippet module."""
    source = f"{_ALIASED_PRELUDE}async def tool(url, auth_headers):\n    {call}\n"
    return _request_auth_failures_in_source(source)


def test_a_hop_through_an_aliased_to_thread_is_inspected_like_to_thread():
    """``from asyncio import to_thread as tt``: bare, around a partial, with and without a bearer."""
    for call in (
        "await tt(requests.get, url)",
        "await tt(partial(requests.get, url))",
        "await tt(partial(requests.get, url, headers={'X-Other': '1'}))",
    ):
        assert _aliased_snippet(call) == (["tool:5"], ["tool:5"]), call
    for call in (
        "await tt(requests.get, url, headers=_auth_headers())",
        "await tt(partial(requests.get, url, headers=_auth_headers()))",
        "await tt(partial(requests.get, url), headers=_auth_headers())",
    ):
        assert _aliased_snippet(call) == ([], ["tool:5"]), call


def test_the_keywords_an_aliased_hop_passes_replace_the_ones_a_partial_binds_for_auth():
    """The bearer counts only if it is in the headers that are sent, under the alias too."""
    replaced = "await tt(partial(requests.get, url, headers=_auth_headers()), headers=None)"
    assert _aliased_snippet(replaced) == (["tool:5"], ["tool:5"])
    # The reverse: a bad header bound in the partial, replaced by a good one.
    restored = (
        "await tt(partial(requests.get, url, headers={'X-Other': '1'}), headers=_auth_headers())"
    )
    assert _aliased_snippet(restored) == ([], ["tool:5"])


@pytest.mark.parametrize("name", READER_ALIAS_SOURCES)
def test_a_hop_alias_is_read_through_the_census(name: str):
    """A request handed to the alias is inspected only if the alias is a hop
    (``_to_thread_aliases``); otherwise the call is made through ``tt``, which is no request."""
    # ``requests.get`` is read through the census's view; ``get`` imported from ``requests`` only by
    # this guard's own match on a ``to_thread`` callee (``_is_to_thread_callee``).
    for imports, call in (
        ("import requests\n", "tt(requests.get, url)"),
        ("from requests import get\n", "tt(get, url)"),
    ):
        source, is_hop = alias_source(name, call)
        failures, inspected = _request_auth_failures_in_source(imports + source)
        assert bool(inspected) is is_hop and failures == inspected, (
            name,
            call,
            failures,
            inspected,
        )
