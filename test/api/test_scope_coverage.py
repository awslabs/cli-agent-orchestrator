"""H4 — scope coverage across mutating routes.

Two layers of assurance:

* a **guard test** that enumerates the live FastAPI route table and asserts every
  mutating route (POST/PUT/PATCH/DELETE) carries a ``require_any_scope``
  dependency, so a future route cannot silently regress the coverage;
* **enforcement tests** that, with auth enabled, a ``cao:read`` token is 403'd on
  a write route and a ``cao:write`` token is 403'd on an admin (delete) route,
  while the matching scope is admitted past the dependency.

Default-off behavior (the dependency returns the full scope set and enforces
nothing) is covered by the existing endpoint suites, which exercise these routes
with no auth configured.
"""

from unittest.mock import patch

import pytest

from cli_agent_orchestrator.api.main import app
from cli_agent_orchestrator.security import auth

# Mutating HTTP methods that must be scope-gated when present on a route.
_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# Routes that use a mutating verb but perform no state change, so they are
# intentionally not scope-gated. ``POST /workflows/validate`` only parses and
# validates a spec file (read-only), mirroring a GET. ``/agents/profiles/templates/validate``
# and ``/agents/profiles/templates/preview`` are POSTs for the same reason — their config
# travels in a JSON body — and mutate nothing (schema check / template render).
# ``/agents/profiles/validate`` is the same shape: the profile content travels in
# a JSON body and is checked against the profile schema without being persisted.
# ``POST /flows/validate`` checks a flow definition and writes nothing; it is gated at the
# read floor.
_EXEMPT = {
    ("POST", "/workflows/validate"),
    ("POST", "/flows/validate"),
    ("POST", "/agents/profiles/templates/validate"),
    ("POST", "/agents/profiles/templates/preview"),
    ("POST", "/agents/profiles/validate"),
}


def _has_scope_dependency(route) -> bool:
    """True if ``route`` has a ``require_any_scope`` dependency anywhere in its tree."""
    stack = list(getattr(route.dependant, "dependencies", []))
    while stack:
        dep = stack.pop()
        call = getattr(dep, "call", None)
        if call is not None and "require_any_scope" in getattr(call, "__qualname__", ""):
            return True
        stack.extend(getattr(dep, "dependencies", []))
    return False


def _mutating_routes():
    for route in app.routes:
        methods = getattr(route, "methods", None)
        if not methods:
            continue
        mutating = methods & _MUTATING_METHODS
        if not mutating:
            continue
        yield route, mutating


def test_every_mutating_route_is_scope_gated():
    """No mutating route may be missing a scope dependency (regression guard)."""
    missing = []
    for route, mutating in _mutating_routes():
        if any((m, route.path) in _EXEMPT for m in mutating):
            continue
        if not _has_scope_dependency(route):
            missing.append(f"{sorted(mutating)} {route.path}")
    assert not missing, "mutating routes missing a require_any_scope dependency: " + ", ".join(
        missing
    )


# --------------------------------------------------------------------------- #
# Disclosure-bearing GET routes.
#
# The mutating-route guard above cannot see the failure mode the agent-plugins
# adoption audit found (R2): `GET /plugins` shipped with no scope dependency while
# disclosing every plugin's source path plus the terminal IDs, session names,
# profile names and skill names of running work. Nothing enumerated GETs, so
# nothing caught it.
#
# Gating all 28 pre-existing ungated reads is NOT the fix — it would change the
# auth posture of shipped routes and could break existing unauthenticated readers,
# the same trade-off recorded for the `/workflows` reads below. So the guard
# inverts the default for GETs and pins today's state as data: a GET route must
# either carry a scope dependency or appear in `_OPEN_READS`. A new route is
# gated by default, and opening one becomes a visible, reviewable diff to this
# list rather than an omission nobody sees.
#
# `/plugins` is deliberately ABSENT from this list: it is gated.
# --------------------------------------------------------------------------- #
_OPEN_READS = {
    # Protocol/discovery surfaces that must answer before a caller can hold a
    # token at all, and CAO's liveness probe.
    "/.well-known/oauth-protected-resource",
    "/health",
    # Static profile schema/template metadata, identical on every install. The
    # profile *content* routes (`/agents/profiles`, `/agents/profiles/{name}`,
    # `/agents/profiles/search`) and `/agents/providers` (which provider
    # binaries exist on this host) are gated and so are deliberately absent.
    "/agents/profiles/schema",
    "/agents/profiles/templates",
    "/agents/profiles/templates/{category}/{name}/schema",
    # AG-UI event stream; carries its own auth story.
    "/agui/v1/stream",
    # Every settings read (`/settings/agent-dirs`, `/settings/skill-dirs`,
    # `/settings/memory`) and every live session and terminal read — `/sessions`,
    # `/sessions/{name}/terminals`, `/terminals/{terminal_id}` and its inbox,
    # working-directory, memory-context and output reads — is scope-gated, which
    # is the direction that motivated gating `/plugins`.
}


def _api_get_routes():
    """Every GET route that FastAPI resolved a dependency tree for.

    Skips the routes Starlette mounts itself — ``/docs``, ``/redoc``,
    ``/openapi.json``, ``/docs/oauth2-redirect`` — which have no ``dependant`` and
    are not application endpoints.
    """
    for route in app.routes:
        methods = getattr(route, "methods", None) or set()
        if "GET" not in methods:
            continue
        if getattr(route, "dependant", None) is None:
            continue
        yield route


def test_every_disclosure_bearing_get_route_is_gated_or_explicitly_open():
    """A GET route is scope-gated unless it is listed as deliberately open.

    The assertion is one-directional on purpose: it fails for a *new* ungated GET,
    not for one that becomes gated. Tightening a route should never require
    editing a test to permit it.
    """
    unlisted = [
        route.path
        for route in _api_get_routes()
        if not _has_scope_dependency(route) and route.path not in _OPEN_READS
    ]
    assert not unlisted, (
        "ungated GET route(s) not listed in _OPEN_READS: "
        + ", ".join(sorted(unlisted))
        + ". Add a scope dependency, or add the path to _OPEN_READS with a comment "
        "saying what it discloses and why that is acceptable."
    )


def test_the_open_reads_list_has_no_stale_entries():
    """Keeps `_OPEN_READS` honest in the other direction.

    Without this, a path that was gated (or deleted) would linger in the list and
    silently pre-authorize a *future* route that happened to reuse the path. This
    test is why gating a route requires removing it from the list — which is the
    reviewable diff the list exists to produce.
    """
    registered_ungated = {
        route.path for route in _api_get_routes() if not _has_scope_dependency(route)
    }
    stale = sorted(_OPEN_READS - registered_ungated)
    assert not stale, (
        "_OPEN_READS lists path(s) that are no longer ungated GET routes: "
        + ", ".join(stale)
        + ". Remove them — a stale entry would pre-authorize a future route reusing the path."
    )


def test_plugins_list_is_gated_and_not_exempted():
    """`GET /plugins` specifically — the route the audit found ungated (R2).

    Named rather than left to the generic guard because the generic guard would
    also pass if someone added `/plugins` to `_OPEN_READS`, and that would be
    exactly the regression. This asserts the route carries the dependency AND that
    the exemption list does not mention it.
    """
    matches = [route for route in _api_get_routes() if route.path == "/plugins"]
    assert matches, "GET /plugins is not registered"
    assert _has_scope_dependency(matches[0]), "GET /plugins lost its scope dependency"
    assert "/plugins" not in _OPEN_READS, "GET /plugins must not be exempted from the read floor"


def _override_scopes(scopes):
    async def _dep():
        return list(scopes)

    return _dep


@pytest.fixture
def auth_on(monkeypatch):
    """Enable the auth layer for enforcement tests."""
    monkeypatch.setenv("CAO_AUTH_JWKS_URI", "https://idp.example/jwks")


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.pop(auth.get_current_scopes, None)


def test_read_token_forbidden_on_write_route(client, auth_on):
    """A cao:read token is 403'd on a write-gated route (POST /settings/skill-dirs)."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_READ])
    resp = client.post("/settings/skill-dirs", json={"extra_dirs": []})
    assert resp.status_code == 403


def test_prompt_answer_requires_write_scope(client, auth_on):
    """An answer types into a terminal; read permission must never admit it."""
    payload = {"answer": "y", "status_generation": 7}
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_READ])
    assert client.post("/terminals/abcd1234/answer", json=payload).status_code == 403
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_WRITE])
    with patch("cli_agent_orchestrator.api.main.terminal_service.get_terminal") as get_terminal:
        get_terminal.return_value = {"status": "idle", "status_generation": 7}
        assert client.post("/terminals/abcd1234/answer", json=payload).status_code == 409


def test_write_token_admitted_on_write_route(client, auth_on):
    """A cao:write token passes the dependency on a write-gated route (not 403)."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_WRITE])
    resp = client.post("/settings/skill-dirs", json={"extra_dirs": []})
    assert resp.status_code != 403


def test_write_token_forbidden_on_admin_route(client, auth_on):
    """A cao:write token is 403'd on an admin (delete) route (DELETE /memory/{key})."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_WRITE])
    resp = client.delete("/memory/some-key")
    assert resp.status_code == 403


def test_admin_token_admitted_on_admin_route(client, auth_on):
    """A cao:admin token passes the admin-gated dependency (not 403)."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_ADMIN])
    resp = client.delete("/memory/some-key")
    assert resp.status_code != 403


# ---------------------------------------------------------------------------
# PR 526 review — SHOULD-FIX: the diagnostics bundle must be scope-gated.
#
# GET /workflows/runs/{id}/diagnostics returns the run's `inputs` (its raw
# inputs_json, passed through sanitize_output — which is transport hygiene, NOT
# secret redaction, so a credential passed as a workflow input comes back
# verbatim) plus capture-gated output excerpts. It had NO require_any_scope
# dependency, so with auth enabled ANY valid token could export it.
# ---------------------------------------------------------------------------
def test_diagnostics_route_is_scope_gated():
    """The wiring guard: the diagnostics route carries a require_any_scope dep."""
    routes = [
        r for r in app.routes if getattr(r, "path", None) == "/workflows/runs/{run_id}/diagnostics"
    ]
    assert routes, "diagnostics route not found in the route table"
    for route in routes:
        assert _has_scope_dependency(route), "diagnostics route lost its scope gate"


def test_unscoped_token_forbidden_on_diagnostics(client, auth_on):
    """A token carrying NO recognized scope is 403'd on the diagnostics export."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([])
    resp = client.get("/workflows/runs/r1/diagnostics")
    assert resp.status_code == 403


def test_read_token_admitted_on_diagnostics(client, auth_on):
    """A cao:read token passes the dependency (404 for an unknown run, not 403)."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_READ])
    resp = client.get("/workflows/runs/r1/diagnostics")
    assert resp.status_code != 403


def test_unscoped_token_forbidden_on_vault_status(client, auth_on):
    """Vault operational status is read-scoped even though it is content-free."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([])
    resp = client.get("/memory/vault/status")
    assert resp.status_code == 403


def test_read_token_admitted_on_vault_status(client, auth_on):
    """A read token reaches the status handler rather than being scope-rejected."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_READ])
    resp = client.get("/memory/vault/status")
    assert resp.status_code != 403


# ---------------------------------------------------------------------------
# PR 526 human review — BLOCKING: every payload-bearing run READ route must be
# scope-gated, not just /diagnostics.
#
# The review's point: GET /workflows/runs/{run_id} (inspect) returns every step's
# full `output_json` and `error` text — strictly MORE payload than /diagnostics,
# whose excerpts are capture-gated — and GET .../events and GET .../compare carry
# error_kind / reason / validation_result / output_ref and terminal-offset
# coordinates. All three shipped with no require_any_scope dependency while
# /diagnostics was deliberately gated, so the most payload-bearing read route
# escaped the PR's own scope model.
#
# Table-driven (not one test per route) so a future run read route added without
# a gate fails here. The expected paths are hard-coded literals rather than
# derived from the route table — a fixture sourced from the value under test
# would stay green if a route were renamed or dropped.
#
# SCOPE OF THIS CLAIM (PR #526 review fix cycle 1): this list is the set of
# payload-bearing read routes #504 OWNS, not an exhaustive inventory of every
# route that can return captured content. Specifically it does NOT include
# ``GET /terminals/{id}/output`` — that route predates #504 and the wider
# ``/terminals/*`` surface is uniformly ungated, so gating one pre-existing member
# of it is a separate, deliberate decision about that whole surface rather than
# part of this PR. ``GET /terminals/{id}/output/range`` IS included: #504 added it.
# Do not read a passing run here as "every content-returning route is gated."
# ---------------------------------------------------------------------------
_GATED_RUN_READ_ROUTES = [
    "/workflows/runs/{run_id}",
    "/workflows/runs/{run_id}/events",
    "/workflows/runs/{run_id}/compare",
    "/workflows/runs/{run_id}/diagnostics",
    "/terminals/{terminal_id}/output/range",
]


def _get_routes_for_path(path: str):
    """Every GET route registered at exactly ``path``."""
    return [
        r
        for r in app.routes
        if getattr(r, "path", None) == path and "GET" in (getattr(r, "methods", None) or set())
    ]


@pytest.mark.parametrize("path", _GATED_RUN_READ_ROUTES)
def test_payload_bearing_run_read_route_is_scope_gated(path):
    """Each payload-bearing run read route carries a require_any_scope dependency."""
    routes = _get_routes_for_path(path)
    assert routes, f"GET {path} not found in the route table"
    for route in routes:
        assert _has_scope_dependency(route), f"GET {path} is missing its scope gate"


@pytest.mark.parametrize("url", ["/workflows/runs/r1", "/workflows/runs/r1/events"])
def test_unscoped_token_forbidden_on_run_read_routes(client, auth_on, url):
    """A token carrying NO recognized scope is 403'd on inspect and events."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([])
    resp = client.get(url)
    assert resp.status_code == 403


def test_unscoped_token_forbidden_on_compare(client, auth_on):
    """A token carrying NO recognized scope is 403'd on compare.

    Separate from the parametrized pair because ``?against=`` is required: without
    it FastAPI would 422 on validation and never reach the scope dependency, so
    the 403 would prove nothing about the gate.
    """
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([])
    resp = client.get("/workflows/runs/r1/compare", params={"against": "r2"})
    assert resp.status_code == 403


@pytest.mark.parametrize("url", ["/workflows/runs/r1", "/workflows/runs/r1/events"])
def test_read_token_admitted_on_run_read_routes(client, auth_on, url):
    """A cao:read token passes the gate on inspect and events (404/200, never 403)."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_READ])
    resp = client.get(url)
    assert resp.status_code != 403


# --------------------------------------------------------------------------- #
# PR #525 review — the two NEW #505 run-read routes carry a read-scope gate.
#
# Scoped deliberately to the two routes issue #505 ADDED. The two pre-existing
# sibling reads (``GET /workflows``, ``GET /workflows/{name}``) are equally ungated
# and are left alone: gating them would change the auth posture of shipped routes
# and could break an existing unauthenticated reader, which is a bigger risk than
# the residual asymmetry.
#
# INTEGRATION NOTE (#504 merge): ``GET /workflows/runs/{run_id}`` was listed here
# as a third ungated sibling. It is NO LONGER ungated — issue #504 enriched that
# handler in place to the payload-bearing ``RunInspection`` shape and gated it with
# ``require_any_scope(READ, WRITE, ADMIN)``. Its gate is asserted above, in the
# PR 526 block (``test_read_token_admitted_on_run_read_routes``).
# --------------------------------------------------------------------------- #
_NEW_505_READ_ROUTES = [
    ("GET", "/workflows/runs"),
    ("GET", "/workflows/runs/{run_id}/result"),
]


@pytest.mark.parametrize("method,path", _NEW_505_READ_ROUTES)
def test_new_505_read_routes_declare_a_scope_dependency(method, path):
    """Structural guard: the dependency is present on the route object.

    This is the half that CANNOT be faked by ambient config. ``is_auth_enabled()`` is
    default-off (true only when ``AUTH0_DOMAIN`` or ``CAO_AUTH_JWKS_URI`` is set) and
    ``require_any_scope`` hands back the full scope set when auth is off — so a plain
    "the route still returns 200" test passes whether or not the dependency exists at
    all. Asserting on the route table instead makes the guard real.
    """
    matches = [
        r
        for r in app.routes
        if getattr(r, "path", None) == path and method in (getattr(r, "methods", None) or set())
    ]
    assert matches, f"{method} {path} is not registered"
    assert _has_scope_dependency(matches[0]), f"{method} {path} has no require_any_scope dependency"


def test_scopeless_token_forbidden_on_run_list(client, auth_on):
    """Enforcement: a token holding none of read/write/admin is 403'd on the run list.

    403 (not 401) is the correct expectation here: ``require_any_scope`` itself raises
    403 for a token that authenticated but lacks the scope, while 401 comes from
    ``get_current_scopes`` upstream on a missing/invalid token.
    """
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([])
    resp = client.get("/workflows/runs")
    assert resp.status_code == 403


def test_scopeless_token_forbidden_on_run_result(client, auth_on):
    """Enforcement: same for the result route, which exposes per-step output blobs."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([])
    resp = client.get("/workflows/runs/whatever/result")
    assert resp.status_code == 403


def test_read_token_admitted_on_run_list(client, auth_on):
    """A cao:read token PASSES the gate (not 403) — the point of including SCOPE_READ.

    Guards the over-restriction failure mode: gating these reads on write/admin only
    would lock out exactly the read-only callers they exist for.
    """
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_READ])
    resp = client.get("/workflows/runs")
    assert resp.status_code != 403


def test_write_token_still_admitted_on_run_list(client, auth_on):
    """A cao:write token keeps working — existing write-scoped callers must not break."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_WRITE])
    resp = client.get("/workflows/runs")
    assert resp.status_code != 403


# --------------------------------------------------------------------------
# Profile write routes (#510 PR B)
#
# All three mutating routes accept cao:write or cao:admin, so a single credential
# covers the create/edit/delete cycle #510 specifies. Scopes are a flat set, not
# a hierarchy — ``require_any_scope`` tests membership — so gating DELETE on
# admin alone would 403 a caller holding exactly cao:write and leave a client
# able to create and edit a profile unable to remove it. Most other DELETE
# routes here are admin-only, but they remove running or generated state
# (sessions, terminals, workflows, flows, bulk memory); a profile is an authored
# document, like DELETE /memory/relationships/{id}, which is also write-or-admin.
# --------------------------------------------------------------------------


def test_read_token_forbidden_on_profile_create(client, auth_on):
    """A cao:read token cannot create a profile."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_READ])
    resp = client.post("/agents/profiles", json={"name": "x", "content": "---\nname: x\n---\n"})
    assert resp.status_code == 403


def test_write_token_admitted_on_profile_create(client, auth_on):
    """A cao:write token passes the create dependency."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_WRITE])
    resp = client.post("/agents/profiles", json={"name": "x", "content": "---\nname: x\n---\n"})
    assert resp.status_code != 403


def test_write_token_admitted_on_profile_replace(client, auth_on):
    """A cao:write token passes the replace dependency."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_WRITE])
    resp = client.put("/agents/profiles/x", json={"content": "---\nname: x\n---\n"})
    assert resp.status_code != 403


def test_read_token_forbidden_on_profile_delete(client, auth_on):
    """A cao:read token cannot delete a profile — deletion is still a mutation."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_READ])
    resp = client.delete("/agents/profiles/x")
    assert resp.status_code == 403


def test_write_token_admitted_on_profile_delete(client, auth_on):
    """A cao:write token passes the deletion dependency.

    Changed during the PR #585 review. DELETE was briefly admin-only, which
    contradicted the contract published in #510 and would have broken the
    documented create/edit/delete workflow for a write-scoped client, since
    holding cao:write grants no admin privilege under a flat scope set.
    """
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_WRITE])
    resp = client.delete("/agents/profiles/x")
    assert resp.status_code != 403


def test_admin_token_admitted_on_profile_delete(client, auth_on):
    """A cao:admin token passes the deletion dependency."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_ADMIN])
    resp = client.delete("/agents/profiles/x")
    assert resp.status_code != 403


# --------------------------------------------------------------------------
# PR #585 review — the NEW #510 read route carries a read-scope gate.
#
# Scoped deliberately to the one route this PR ADDED, following the precedent
# the #505 block above set. The pre-existing profile reads (``GET
# /agents/profiles``, ``/search``, ``/templates``, ``/schema``, ``/{name}``) are
# equally ungated and are left alone: tightening shipped routes could break an
# existing unauthenticated reader.
#
# The gate matters more on this route than on those siblings because
# ``_read_agent_profile_source`` returns the stored bytes verbatim, across the
# local, provider, extra and built-in stores, including documents that fail to
# parse. The parsed route can only return what the model accepts.
# --------------------------------------------------------------------------
_NEW_510_READ_ROUTES = [
    ("GET", "/agents/profiles/{name}/source"),
]


@pytest.mark.parametrize("method,path", _NEW_510_READ_ROUTES)
def test_new_510_read_routes_declare_a_scope_dependency(method, path):
    """Structural guard: the dependency is present on the route object.

    Asserting on the route table rather than on a status code, for the reason the
    #505 version of this test spells out: ``is_auth_enabled()`` is default-off and
    ``require_any_scope`` hands back the full scope set when auth is off, so a
    "the route still returns 200" test passes whether or not the dependency
    exists at all. That is exactly how this route shipped ungated.
    """
    matches = [
        r
        for r in app.routes
        if getattr(r, "path", None) == path and method in (getattr(r, "methods", None) or set())
    ]
    assert matches, f"{method} {path} is not registered"
    assert _has_scope_dependency(matches[0]), f"{method} {path} has no require_any_scope dependency"


def test_scopeless_token_forbidden_on_profile_source(client, auth_on):
    """Enforcement: a token holding none of read/write/admin is 403'd on the source read."""
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([])
    resp = client.get("/agents/profiles/x/source")
    assert resp.status_code == 403


def test_read_token_admitted_on_profile_source(client, auth_on):
    """A cao:read token PASSES the gate — this is an authoring read, not a mutation.

    Guards the over-restriction failure mode: gating on write/admin only would
    lock out a read-only client that legitimately needs the unresolved document,
    which is the safe one to read since it never returns substituted secrets.
    """
    app.dependency_overrides[auth.get_current_scopes] = _override_scopes([auth.SCOPE_READ])
    resp = client.get("/agents/profiles/x/source")
    assert resp.status_code != 403
