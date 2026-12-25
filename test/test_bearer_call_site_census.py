"""Every request to the local API carries the local bearer (#990).

``test_bearer_scope_boundary.py`` (#822) polices one half of the bearer rule:
an UNSCOPED ``_auth_headers()`` must never be paired with a URL that is not
built on ``API_BASE_URL``, so this node's token cannot leak to another node.
It deliberately skips any call with no ``headers=`` kwarg at all
(``if headers is None: continue``), because a call that sends nothing cannot
leak anything.

This module polices the other half, which that skip left open: a call to the
local API that sends NO bearer. Nearly every route the MCP server talks to
carries a ``require_any_scope`` dependency, so on an auth-enabled server a
bearer-less request gets ``401 missing bearer token``. Two of the call sites
#990 found were fail-closed authorization lookups
(``_require_discovery_marker`` and the ``_target_binding_denial`` fetch in
``_send_user_prompt_answer``), where a 401 is swallowed by the surrounding
``except`` and re-emitted as a refusal -- so auth turned into a denial of
function for exactly the callers the gate exists to admit, with no visible
transport error.

A convention does not stop the next tool from being added without
``headers=``; that is how twenty-plus sites accumulated before #822 and how
fourteen more survived it. So this walks the tree and fails on any
``requests.<verb>()`` whose URL is built on a base-URL name and whose headers
do not come from a bearer helper -- directly, or through a local variable
assigned from one. New exemptions go in ``ALLOWLIST`` with a reason; it is
expected to stay empty.
"""

import ast
from pathlib import Path
from test._support import src_ast

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "cli_agent_orchestrator"

VERBS = {"get", "post", "put", "patch", "delete", "head", "request"}

#: Seed names that resolve to an ``Authorization: Bearer`` header dict.
#: ``_inbox_headers`` is here because it composes ``_auth_headers_for`` rather
#: than writing the header itself. The rest of the set is DISCOVERED from the
#: tree by :func:`_discover_bearer_helpers` -- there is one such helper per
#: module by design (each module's tests patch its own ``get_local_bearer``),
#: so a hardcoded list would go stale the moment a fifth module appears.
BEARER_HELPER_SEEDS = {"_inbox_headers"}

#: Names a URL expression may be built on that denote a CAO node's API root.
BASE_URL_NAMES = {"API_BASE_URL", "base_url", "base", "target_base_url"}

#: ``{"path:line": "reason"}`` for a local-API call that legitimately sends no
#: bearer. Expected empty: an unauthenticated route still accepts the header,
#: so "the route has no scope guard" is not a reason to omit it.
ALLOWLIST: dict[str, str] = {}


def _discover_bearer_helpers() -> set[str]:
    """Every function under ``src/`` that produces an ``Authorization`` header.

    A helper qualifies if its body mentions the literal ``"Authorization"``
    (``headers["Authorization"] = ...`` or a dict literal) or if it returns the
    result of another discovered helper. Two passes settle the second case
    (``_auth_headers_for`` -> ``_auth_headers``), which is as deep as the real
    chains go.
    """
    # A later ``def`` of the same name replaces an earlier one, so keep only the
    # last node per name and unparse those: ~1,000 of the ~5,500 defs are
    # shadowed, and ``ast.unparse`` is the expensive step at import time.
    last_def: dict[str, ast.AST] = {}
    for path in sorted(SRC.rglob("*.py")):
        tree = src_ast.parse_file(path)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                last_def[node.name] = node
    # Body only: the ``def <name>`` line would let a helper match itself
    # by substring (``elastic_worker_gateway_headers`` contains ``_headers``).
    bodies: dict[str, str] = {
        name: ast.unparse(ast.Module(body=node.body, type_ignores=[]))
        for name, node in last_def.items()
    }
    found = {name for name, body in bodies.items() if "'Authorization'" in body}
    for _ in range(2):
        found |= {
            name
            for name, body in bodies.items()
            if any(helper in body for helper in found) and "header" in name.lower()
        }
    return found | BEARER_HELPER_SEEDS


BEARER_HELPERS = _discover_bearer_helpers()


def _is_requests_call(node: ast.Call) -> bool:
    func = node.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr in VERBS
        and isinstance(func.value, ast.Name)
        and func.value.id == "requests"
    )


def _is_partial(func: ast.AST) -> bool:
    """``functools.partial`` or a bare ``partial`` (``from functools import partial``)."""
    return (isinstance(func, ast.Name) and func.id == "partial") or (
        isinstance(func, ast.Attribute)
        and func.attr == "partial"
        and isinstance(func.value, ast.Name)
        and func.value.id == "functools"
    )


def _partial_of(expr: ast.AST) -> ast.Call | None:
    """``expr`` if it is ``partial(<name or attribute>, ...)``, else ``None``.

    What it binds may be any callable that is named: ``requests.get``, ``_post_json``,
    ``client.post``. ``partial`` of a call, a lambda or another partial is not named, and is not
    read.
    """
    if (
        isinstance(expr, ast.Call)
        and _is_partial(expr.func)
        and expr.args
        and isinstance(expr.args[0], (ast.Name, ast.Attribute))
    ):
        return expr
    return None


#: The names ``_hop`` reads as a hop without being told: ``asyncio.to_thread`` imported by name, and
#: server.py's ``_long_to_thread``. ``_to_thread_aliases`` finds other names, never these two.
_HOP_FUNCTION_NAMES = frozenset({"to_thread", "_long_to_thread"})


#: The modules ``to_thread`` is imported from, as an alias: the standard library's, by absolute import.
_ASYNCIO_MODULES = frozenset({"asyncio", "asyncio.threads"})


def _is_to_thread_callee(func: ast.AST, names: frozenset[str] | set[str] = frozenset()) -> bool:
    """Does a call to ``func`` hand its first argument to a worker thread, passing keywords on?

    An attribute named ``to_thread`` (``asyncio.to_thread``, ``x.to_thread``), the names
    ``to_thread`` and ``_long_to_thread``, and the names in ``names`` (``_to_thread_aliases``).
    This is the one definition of ``to_thread``'s callee: ``_hop`` and the readers that match it by
    hand (the workflow-auth guard, the terminal-input census) share it. The two bare names are
    read wherever they appear, whatever a function or a class makes of them.
    """
    return (isinstance(func, ast.Attribute) and func.attr == "to_thread") or (
        isinstance(func, ast.Name) and func.id in _HOP_FUNCTION_NAMES | set(names)
    )


def _to_thread_aliases(tree: ast.AST) -> frozenset[str]:
    """The names ``asyncio.to_thread`` is imported under at module level, if bound nowhere else.

    ``from asyncio import to_thread as tt`` makes ``tt(requests.get, url)`` the same hop. A call
    has no way to know that, so every reader derives the names once from the module it has
    already parsed, with this, and passes them to ``_call_through_a_hop``, ``_requests_call_view``
    and ``_hop_partial``. ``_requests_calls`` does it for the readers that walk a tree through it.

    THE RULE. Two imports are read: ``from asyncio import to_thread as X`` and
    ``from asyncio.threads import to_thread as X``, absolute (a relative ``from .asyncio import ...``
    is some other module's), in a module's top-level statements (also inside a top-level ``if``,
    ``try``, ``with``, ``for``, ``while`` or ``match``, never inside a def or a class).
    ``X`` is then a hop only if the module binds ``X`` NOWHERE ELSE: no other import of it, no
    assignment or deletion (``X = ...``, ``del X``, a ``for`` or ``with`` target, a walrus, a
    comprehension target), no parameter (a def's or a lambda's), no def or class named ``X``, no
    ``except ... as X``, no ``match`` capture, no ``global X`` or ``nonlocal X``. If it is bound
    anywhere else, in any scope, it is not a hop anywhere. A name that is a hop in one place and
    something else in another cannot then be read wrongly, which is the one way reading a hop can
    HIDE a violation (the guards read a call that is no hop as one, and credit a partial with the
    keywords of a call that never forwards them, or rewrite a POST helper to the call its first
    argument names). Reading too little only misses that shape.

    NOT seen, so a hop made this way is missed, and no guard reads it:

    - a hop bound by assignment: ``tt = asyncio.to_thread``, ``tt = to_thread``, a chain of names,
      a ``functools.partial(asyncio.to_thread, ...)``, ``tt = a if flag else b``, a tuple or
      attribute target, a walrus, ``getattr(asyncio, "to_thread")``;
    - an alias imported inside a function or a class, and one that is bound anywhere else too;
    - a hop passed in as an argument (``def run(hop): hop(requests.get, url)``), a
      ``run_in_executor`` bound to a name, and any other way to run a function on a thread;
    - an alias spelled ``to_thread`` or ``_long_to_thread``: those are read by name, always.

    ``from asyncio import *`` binds ``to_thread`` itself, which is read; an alias made from it is
    not. A name bound by ``from m import *`` or by ``exec`` cannot be seen, and is not.
    """
    imported: dict[str, int] = {}
    pending = list(getattr(tree, "body", []))
    while pending:  # the module's own statements, not what is inside a def or a class
        node = pending.pop()
        if isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module in _ASYNCIO_MODULES:  # not a relative ``.asyncio``
                for alias in node.names:
                    if alias.name == "to_thread" and alias.asname:
                        imported[alias.asname] = imported.get(alias.asname, 0) + 1
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            pending.extend(
                child
                for child in ast.iter_child_nodes(node)
                if isinstance(child, (ast.stmt, ast.excepthandler, ast.match_case))
            )
    if not imported:
        return frozenset()
    bound: dict[str, int] = {}

    def bind(name: str | None) -> None:
        if name:
            bound[name] = bound.get(name, 0) + 1

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bind(node.id)
        elif isinstance(node, ast.arg):
            bind(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bind(node.name)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
            bind(node.name)
        elif isinstance(node, ast.MatchMapping):
            bind(node.rest)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                bind(name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bind(alias.asname or alias.name.split(".")[0])
        elif type(node).__name__ in {"TypeVar", "TypeVarTuple", "ParamSpec"}:
            bind(node.name)  # a 3.12 type parameter
    return frozenset(
        name
        for name, count in imported.items()
        if bound.get(name) == count and name not in _HOP_FUNCTION_NAMES
    )


def _hop(
    node: ast.Call, to_thread_names: frozenset[str] | set[str] = frozenset()
) -> tuple[ast.expr, list[ast.expr], list[ast.keyword]] | None:
    """For a call that hands a callable to a worker thread: ``(callable, its args, its keywords)``.

    ``to_thread(func, *args, **kwargs)`` and ``_long_to_thread`` (server.py's ``to_thread`` for the
    dedicated long-call pool) pass the keywords on, as does ``to_thread`` under any name in
    ``to_thread_names`` (``_to_thread_aliases``, ``_is_to_thread_callee``);
    ``loop.run_in_executor(executor, func, *args)`` takes none.
    """
    func = node.func
    if _is_to_thread_callee(func, to_thread_names):
        if node.args:
            return node.args[0], node.args[1:], node.keywords
    if isinstance(func, ast.Attribute) and func.attr == "run_in_executor" and len(node.args) >= 2:
        return node.args[1], node.args[2:], []
    return None


def _hop_partial(
    node: ast.AST, to_thread_names: frozenset[str] | set[str] = frozenset()
) -> ast.Call | None:
    """The ``partial(<callable>, ...)`` a thread hop was handed, if that is what it was.

    The hop and the partial inside it each read as the call they make
    (``_call_through_a_hop``); a reader that counts calls skips the inner one, which is the
    same request and sees only the partial's own keywords.
    """
    hop = _hop(node, to_thread_names) if isinstance(node, ast.Call) else None
    return _partial_of(hop[0]) if hop else None


def _call_through_a_hop(
    node: ast.AST, to_thread_names: frozenset[str] | set[str] = frozenset()
) -> ast.Call | None:
    """The call ``node`` makes by handing a named callable to a worker thread, or ``None``.

    ``asyncio.to_thread(f, url, json=...)``, ``_long_to_thread`` or ``to_thread`` under another
    name (``to_thread_names``), ``loop.run_in_executor(executor, f, url)``, and
    ``functools.partial(f, url, json=...)`` standing alone or handed to one of those, are each
    read as ``f(url, json=...)``: the arguments bound in the partial, then those the hop adds,
    and a keyword the hop passes replaces the one the partial binds, as it does when the partial
    is called. ``f`` is a name or an attribute (``_post_json``, ``requests.get``, ``client.post``),
    whatever it is: the caller decides whether it is the call it is looking for. A direct call is
    not a hop and gives ``None``. The result has the location of ``node``.

    Which calls are hops is decided by the callee (``_hop``, with ``_is_to_thread_callee``): an
    attribute named ``to_thread`` or ``run_in_executor``, the names ``to_thread`` and
    ``_long_to_thread``, and the import aliases in ``to_thread_names`` (``_to_thread_aliases``,
    which states the rule). NOT seen
    as hops: a hop bound by assignment (``tt = asyncio.to_thread``), an alias imported inside a
    function, ``functools.partial(asyncio.to_thread, ...)``, a hop passed in as an argument,
    ``getattr(asyncio, "to_thread")``, and any other way to run a function on a thread
    (``executor.submit``, ``loop.call_soon_threadsafe``, ``threading.Thread``, ``anyio``). Nor is a
    callable that is not named (a lambda, a call, a partial of a partial):
    ``to_thread(lambda: requests.get(url))`` makes the request in the thread, and this reads no
    request in it.

    This is the one place that reads what a hop hands to a thread. ``_requests_call_view`` (for
    ``requests.<verb>``) is built on it. The launch guard reads it for every launch POST,
    ``requests`` or a helper such as ``_post_json``, and the create-timeout scanner reads it for a
    helper, so no reader can disagree with another about a hop, a ``partial`` or a
    ``run_in_executor``.
    """
    if not isinstance(node, ast.Call):
        return None
    own = _partial_of(node)
    if own is not None:
        view = ast.Call(func=own.args[0], args=own.args[1:], keywords=own.keywords)
        return ast.copy_location(view, node)
    hop = _hop(node, to_thread_names)
    if hop is None:
        return None
    target, args, keywords = hop
    bound = _partial_of(target)
    if bound is not None:
        # A keyword the hop passes replaces the same keyword bound in the partial.
        passed = {keyword.arg for keyword in keywords if keyword.arg is not None}
        kept = [keyword for keyword in bound.keywords if keyword.arg not in passed]
        view = ast.Call(
            func=bound.args[0], args=[*bound.args[1:], *args], keywords=[*kept, *keywords]
        )
    elif isinstance(target, (ast.Name, ast.Attribute)):
        view = ast.Call(func=target, args=args, keywords=keywords)
    else:
        return None
    return ast.copy_location(view, node)


def _requests_call_view(
    node: ast.AST, to_thread_names: frozenset[str] | set[str] = frozenset()
) -> ast.Call | None:
    """The ``requests.<verb>(...)`` call ``node`` makes, or ``None`` if it makes none.

    A hop handed to a worker thread, ``asyncio.to_thread(requests.get, url, ...)``, is
    viewed as the call it makes, ``requests.get(url, ...)``, with the same keywords.
    Matching only a direct call left every hop written that way unseen (#1883).

    ``functools.partial(requests.get, url, headers=...)`` is viewed the same way: the arguments
    bound in the partial, then those the hop adds, are the call's, and a keyword the hop passes
    replaces the one bound in the partial, as it does when the partial is called. That holds
    for a partial standing alone and for one handed to ``to_thread``, ``_long_to_thread`` or
    ``run_in_executor``. A partial of anything but a ``requests`` verb is not a request.

    The hop and partial shapes are read by ``_call_through_a_hop``, and this keeps the ones that
    make a ``requests.<verb>`` call. Readers: this census, ``test_bearer_scope_boundary.py``,
    ``test/api/test_workflow_authoring_client_auth.py`` and ``test_synchronous_create_timeout_boundary.py``
    read requests through this view; ``test_launch_path_invariant.py`` reads
    ``_call_through_a_hop`` itself, and the create-timeout scanner reads it as well for a POST
    helper such as ``_post_json``; the workflow-auth guard and
    ``test_orchestrated_input_guard_invariants.py`` match a ``to_thread`` call by hand, with
    ``_is_to_thread_callee`` and ``_to_thread_aliases``. Teach a new shape in
    ``_call_through_a_hop``, and add a case to each reader.
    """
    if not isinstance(node, ast.Call):
        return None
    if _is_requests_call(node):
        return node
    view = _call_through_a_hop(node, to_thread_names)
    return view if view is not None and _is_requests_call(view) else None


def _requests_calls(tree: ast.AST):
    """``(node, view)`` for every request in ``tree``, each counted once.

    ``to_thread(partial(requests.get, url))`` holds two nodes that would each be viewed as the
    request: the hop, and the partial inside it. The hop is seen first and takes the partial
    with it, so the request is checked, and counted, once.
    """
    consumed: set[int] = set()
    aliases = _to_thread_aliases(tree)
    for node in ast.walk(tree):
        if id(node) in consumed:
            continue
        view = _requests_call_view(node, aliases)
        if view is None:
            continue
        inner = _hop_partial(node, aliases)
        if inner is not None:
            consumed.add(id(inner))
        yield node, view


def _url_argument(node: ast.Call):
    """``requests.<verb>(url, ...)`` or ``requests.request(method, url, ...)``."""
    for kw in node.keywords:
        if kw.arg == "url":
            return kw.value
    index = 1 if isinstance(node.func, ast.Attribute) and node.func.attr == "request" else 0
    return node.args[index] if len(node.args) > index else None


def _base_url_name(url: ast.AST) -> str | None:
    """The base-URL name this URL expression is built on, if any."""
    for sub in ast.walk(url):
        if isinstance(sub, ast.Name) and sub.id in BASE_URL_NAMES:
            return sub.id
        if isinstance(sub, ast.Attribute) and sub.attr in BASE_URL_NAMES:
            return sub.attr
    return None


def _called_names(expr: ast.AST):
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Call):
            f = sub.func
            if isinstance(f, ast.Name):
                yield f.id
            elif isinstance(f, ast.Attribute):
                yield f.attr


def _header_sources(path: Path, tree: ast.AST) -> dict[str, dict[str, set[str]]]:
    """Per enclosing function, ``name -> helper names its assignments call``.

    Several call sites hoist the headers into a local
    (``auth_headers = mcp_utils._auth_headers() or None``) and pass
    ``headers=auth_headers``; without this the walker would read that as a
    missing bearer.
    """
    scopes: dict[str, dict[str, set[str]]] = {}

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, f"{scope}.{child.name}")
                continue
            if isinstance(child, (ast.Assign, ast.AnnAssign)):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                if child.value is not None:
                    names = set(_called_names(child.value))
                    for target in targets:
                        if isinstance(target, ast.Name):
                            scopes.setdefault(scope, {}).setdefault(target.id, set()).update(names)
            visit(child, scope)

    visit(tree, "<module>")
    return scopes


def _enclosing_scopes(tree: ast.AST) -> dict[int, str]:
    """``id(node) -> dotted scope name`` for every node, so a call can find its locals."""
    out: dict[int, str] = {}

    def visit(node: ast.AST, scope: str) -> None:
        out[id(node)] = scope
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, f"{scope}.{child.name}")
            else:
                visit(child, scope)

    visit(tree, "<module>")
    return out


def _tree_violations(path: Path, tree: ast.AST, rel: Path | str):
    """The rule over one parsed module; ``_violations`` runs it over every file in ``src/``.

    Split out so the self-tests below can run the real rule on a synthetic module.
    """
    assigns = _header_sources(path, tree)
    scopes = _enclosing_scopes(tree)
    for node, call in _requests_calls(tree):
        url = _url_argument(call)
        if url is None:
            continue
        base = _base_url_name(url)
        if base is None:
            continue
        key = f"{rel}:{node.lineno}"
        if key in ALLOWLIST:
            continue
        headers = next((kw.value for kw in call.keywords if kw.arg == "headers"), None)
        if headers is None:
            yield f"{key}: request to {{{base}}} sends no headers -- 401 when auth is enabled"
            continue
        names = set(_called_names(headers))
        # One hop of indirection: ``headers=auth_headers`` where
        # ``auth_headers = _auth_headers() or None`` earlier in the function.
        scope = scopes.get(id(node), "<module>")
        while scope:
            local = assigns.get(scope, {})
            for sub in ast.walk(headers):
                if isinstance(sub, ast.Name) and sub.id in local:
                    names |= local[sub.id]
            scope = scope.rpartition(".")[0]
        if not (names & BEARER_HELPERS):
            yield (
                f"{key}: request to {{{base}}} sends headers that do not come from a "
                f"bearer helper ({sorted(names) or 'no helper call'}) -- "
                f"401 when auth is enabled"
            )


def _violations():
    for path in sorted(SRC.rglob("*.py")):
        tree = src_ast.parse_file(path)
        yield from _tree_violations(path, tree, path.relative_to(SRC.parent.parent))


def test_every_base_url_request_carries_a_bearer_helper():
    violations = list(_violations())
    assert violations == [], "\n" + "\n".join(violations)


def test_the_known_bearer_helpers_are_discovered():
    """Guard the guard: if discovery silently returned an empty set, every call
    site would look unauthenticated (noisy) -- but if it over-matched, every
    call site would look fine (silent). Pin the exact set of real helpers:
    every one of these writes or composes an ``Authorization`` header, and an
    extra name here (e.g. ``elastic_worker_gateway_headers``, which sends no
    bearer) would let a bearer-less call site pass the census."""
    assert BEARER_HELPERS == {
        "_auth_headers",
        "_auth_headers_for",
        "_build_headers",
        "_headers",
        "_inbox_headers",
        "auth_headers_for",
    }
    assert "_mcp_timeout" not in BEARER_HELPERS


def test_the_allowlist_is_empty():
    """An exemption needs a reason AND a maintainer; keep the list honest."""
    assert ALLOWLIST == {}, f"unexpected bearer exemptions: {ALLOWLIST}"


def test_the_census_finds_the_sites_it_polices():
    """Sanity: if a refactor renamed ``requests`` or ``API_BASE_URL``, the walker
    would pass by finding nothing. Assert it still sees the known population.

    The floor sits just under the live count (72: 52 direct calls and 20 thread hops), so a
    walker that stops seeing the thread hops, as one that only matched a direct
    ``requests.<verb>(...)`` does, falls to 52 and fails. Raise it when sites are added."""
    seen = 0
    for path in sorted(SRC.rglob("*.py")):
        tree = src_ast.parse_file(path)
        for _node, call in _requests_calls(tree):
            url = _url_argument(call)
            if url is not None and _base_url_name(url) is not None:
                seen += 1
    assert seen >= 70, f"census found only {seen} base-URL call sites; the walker is likely blind"


def test_the_census_catches_a_stripped_header():
    """Prove the guard bites: synthesise the shape #990 found and re-run the rule."""
    snippet = (
        "import requests\n"
        "API_BASE_URL = 'http://x'\n"
        "def f(terminal_id):\n"
        "    return requests.get(f'{API_BASE_URL}/terminals/{terminal_id}', timeout=5)\n"
    )
    tree = ast.parse(snippet)
    offenders = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _is_requests_call(node)
        and _url_argument(node) is not None
        and _base_url_name(_url_argument(node)) is not None
        and not any(kw.arg == "headers" for kw in node.keywords)
    ]
    assert len(offenders) == 1, "the rule no longer recognises a bearer-less local API call"


_THREADED_PRELUDE = "import asyncio\nimport requests\nAPI_BASE_URL = 'http://x'\n"


def _snippet_violations(body: str) -> list[str]:
    """Run the census's own per-module rule, the one the real scan uses, on ``body``."""
    tree = ast.parse(_THREADED_PRELUDE + body)
    return list(_tree_violations(Path("snippet.py"), tree, "snippet.py"))


def test_the_census_catches_a_stripped_header_on_a_threaded_hop():
    """The shape PR #1892 moved the calls to: no headers on ``asyncio.to_thread(requests.get, ...)``."""
    found = _snippet_violations(
        "async def f():\n"
        "    return await asyncio.to_thread(requests.get, f'{API_BASE_URL}/x', timeout=5)\n"
    )
    assert found == [
        "snippet.py:5: request to {API_BASE_URL} sends no headers -- 401 when auth is enabled"
    ], "the census no longer sees a bearer-less asyncio.to_thread(requests.get, ...) hop"


def test_the_census_catches_a_non_bearer_header_on_a_threaded_hop():
    found = _snippet_violations(
        "async def f():\n"
        "    return await asyncio.to_thread(\n"
        "        requests.get, f'{API_BASE_URL}/x', headers={'X-Other': '1'}, timeout=5\n"
        "    )\n"
    )
    assert len(found) == 1 and "do not come from a bearer helper" in found[0], found


def test_the_census_accepts_a_bearer_on_a_threaded_hop():
    """Control: the same hop with a bearer helper, directly and through a local, is clean."""
    assert (
        _snippet_violations(
            "async def f():\n"
            "    auth_headers = _auth_headers() or None\n"
            "    await asyncio.to_thread(\n"
            "        requests.get, f'{API_BASE_URL}/x', headers=_auth_headers(), timeout=5\n"
            "    )\n"
            "    await asyncio.to_thread(\n"
            "        requests.post, f'{API_BASE_URL}/y', headers=auth_headers, timeout=5\n"
            "    )\n"
        )
        == []
    )


def test_the_census_catches_a_stripped_header_on_a_long_call_hop():
    """Same for ``_long_to_thread``, the helper for the dedicated long-call pool."""
    found = _snippet_violations(
        "async def f():\n"
        "    return await _long_to_thread(requests.post, f'{API_BASE_URL}/x', timeout=5)\n"
    )
    assert found == [
        "snippet.py:5: request to {API_BASE_URL} sends no headers -- 401 when auth is enabled"
    ], "the census no longer sees a bearer-less _long_to_thread(requests.post, ...) hop"


# ``functools.partial(requests.<verb>, ...)`` binds the URL and the keywords before the thread
# runs it, so the hop's own arguments hold neither. Each shape is spelled with both import styles.
_PARTIAL_SPELLINGS = ("functools.partial", "partial")
_PARTIAL_HOPS = {
    "to_thread": "await asyncio.to_thread({p})",
    "long_to_thread": "await _long_to_thread({p})",
    "run_in_executor": "await loop.run_in_executor(None, {p})",
    "standing_alone": "job = {p}",
}


def _partial_snippet(shape: str, spelling: str, partial_args: str, hop_args: str = "") -> str:
    """``body`` for ``_snippet_violations``: a partial, in the given hop shape, on body line 2."""
    p = f"{spelling}(requests.get, {partial_args})"
    if hop_args and shape != "standing_alone":
        p += f", {hop_args}"
    prefix = "from functools import partial\n" if spelling == "partial" else "import functools\n"
    call = _PARTIAL_HOPS[shape].format(p=p)
    return f"{prefix}async def f(loop):\n    {call}\n"


@pytest.mark.parametrize("spelling", _PARTIAL_SPELLINGS)
@pytest.mark.parametrize("shape", _PARTIAL_HOPS)
def test_the_census_catches_a_bearer_less_partial(shape: str, spelling: str):
    found = _snippet_violations(_partial_snippet(shape, spelling, "f'{API_BASE_URL}/x', timeout=5"))
    assert found == [
        "snippet.py:6: request to {API_BASE_URL} sends no headers -- 401 when auth is enabled"
    ], f"the census no longer sees a bearer-less {spelling}(requests.get, ...) ({shape})"


@pytest.mark.parametrize("shape", _PARTIAL_HOPS)
def test_the_census_catches_a_non_bearer_header_in_a_partial(shape: str):
    found = _snippet_violations(
        _partial_snippet(shape, "partial", "f'{API_BASE_URL}/x', headers={'X-Other': '1'}")
    )
    assert len(found) == 1 and "do not come from a bearer helper" in found[0], found


@pytest.mark.parametrize("spelling", _PARTIAL_SPELLINGS)
@pytest.mark.parametrize("shape", _PARTIAL_HOPS)
def test_the_census_accepts_a_bearer_bound_in_a_partial(shape: str, spelling: str):
    """Control: the headers come from a bearer helper, bound in the partial."""
    assert (
        _snippet_violations(
            _partial_snippet(
                shape, spelling, "f'{API_BASE_URL}/x', headers=_auth_headers(), timeout=5"
            )
        )
        == []
    )


@pytest.mark.parametrize("shape", ["to_thread", "long_to_thread"])
def test_the_census_adds_what_the_hop_passes_to_what_the_partial_binds(shape: str):
    """The call's keywords and positionals are the partial's, then the hop's."""
    bearer_in_hop = _partial_snippet(
        shape, "partial", "f'{API_BASE_URL}/x'", "headers=_auth_headers()"
    )
    assert _snippet_violations(bearer_in_hop) == []
    url_in_hop = (
        "from functools import partial\n"
        "async def f():\n"
        f"    await {'asyncio.to_thread' if shape == 'to_thread' else '_long_to_thread'}("
        "partial(requests.get, headers=_auth_headers()), f'{API_BASE_URL}/x')\n"
    )
    assert _snippet_violations(url_in_hop) == []
    bare = (
        "from functools import partial\n"
        "async def f():\n"
        f"    await {'asyncio.to_thread' if shape == 'to_thread' else '_long_to_thread'}("
        "partial(requests.get), f'{API_BASE_URL}/x')\n"
    )
    assert len(_snippet_violations(bare)) == 1


def test_the_census_ignores_a_partial_that_is_not_a_request():
    """A partial of anything but a ``requests`` verb sends nothing, whatever its arguments."""
    assert (
        _snippet_violations(
            "import functools\n"
            "from functools import partial\n"
            "async def f(loop, send):\n"
            "    await asyncio.to_thread(partial(send, f'{API_BASE_URL}/x'), 1)\n"
            "    await _long_to_thread(functools.partial(print, f'{API_BASE_URL}/x'))\n"
            "    await loop.run_in_executor(None, partial(requests.Session))\n"
            "    job = partial(send, f'{API_BASE_URL}/x', headers=None)\n"
        )
        == []
    )


def test_the_census_catches_a_bearer_less_run_in_executor_request():
    found = _snippet_violations(
        "async def f(loop):\n"
        "    await loop.run_in_executor(None, requests.get, f'{API_BASE_URL}/x')\n"
    )
    assert found == [
        "snippet.py:5: request to {API_BASE_URL} sends no headers -- 401 when auth is enabled"
    ]


@pytest.mark.parametrize("shape", ["to_thread", "long_to_thread"])
def test_the_census_reads_the_keyword_the_hop_passes_over_the_one_the_partial_binds(shape: str):
    """``partial`` calls with a keyword given at call time replace the one it binds, so the hop's wins."""
    hop = "asyncio.to_thread" if shape == "to_thread" else "_long_to_thread"

    def body(partial_kw: str, hop_kw: str) -> str:
        return (
            "from functools import partial\n"
            "async def f():\n"
            f"    await {hop}(partial(requests.get, f'{{API_BASE_URL}}/x', {partial_kw}), {hop_kw})\n"
        )

    # A good header bound in the partial is replaced by none: nothing is sent.
    found = _snippet_violations(body("headers=_auth_headers()", "headers=None"))
    assert len(found) == 1 and "do not come from a bearer helper" in found[0], found
    # And the reverse: a bad one bound in the partial is replaced by a good one.
    assert _snippet_violations(body("headers={'X-Other': '1'}", "headers=_auth_headers()")) == []


@pytest.mark.parametrize("shape", ["to_thread", "long_to_thread"])
def test_the_census_reads_the_url_the_hop_passes_over_the_one_the_partial_binds(shape: str):
    hop = "asyncio.to_thread" if shape == "to_thread" else "_long_to_thread"

    def body(partial_url: str, hop_url: str) -> str:
        return (
            "from functools import partial\n"
            "async def f():\n"
            f"    await {hop}(partial(requests.get, url={partial_url}, headers=None), url={hop_url})\n"
        )

    # The URL that is used is the local API's, and no bearer goes with it.
    found = _snippet_violations(body("'http://elsewhere/x'", "f'{API_BASE_URL}/x'"))
    assert len(found) == 1 and "do not come from a bearer helper" in found[0], found
    # The URL that is used is another host's: not this guard's case.
    assert _snippet_violations(body("f'{API_BASE_URL}/x'", "'http://elsewhere/x'")) == []


def test_the_census_reads_a_hop_through_an_aliased_to_thread():
    """``from asyncio import to_thread as tt`` is the same hop, bare or around a partial."""
    prelude = "from asyncio import to_thread as tt\nfrom functools import partial\n"
    bare = (
        f"{prelude}async def f():\n    await tt(requests.get, f'{{API_BASE_URL}}/x', timeout=5)\n"
    )
    wrapped = (
        f"{prelude}async def f():\n    await tt(partial(requests.get, f'{{API_BASE_URL}}/x'))\n"
    )
    for snippet in (bare, wrapped):
        assert _snippet_violations(snippet) == [
            "snippet.py:7: request to {API_BASE_URL} sends no headers -- 401 when auth is enabled"
        ], snippet
    # A bearer the alias's hop passes is the bearer the partial's request sends.
    hop_bearer = (
        f"{prelude}async def f():\n"
        "    await tt(partial(requests.get, f'{API_BASE_URL}/x'), headers=_auth_headers())\n"
    )
    assert _snippet_violations(hop_bearer) == []
    # An alias for anything but ``to_thread`` is not a hop.
    other = (
        "from asyncio import sleep as tt\n"
        "async def f():\n"
        "    await tt(requests.get, f'{API_BASE_URL}/x')\n"
    )
    assert _snippet_violations(other) == []


# ``_to_thread_aliases``: an alias is read only if it is imported at module level and bound nowhere
# else in the module. The call below is made through ``tt``: if ``tt`` is a hop, the bearer the call
# passes is the partial's and nothing is reported; if it is not, the partial is the request, and has
# none.
_NO_HEADERS = "request to {API_BASE_URL} sends no headers -- 401 when auth is enabled"
_HOP_CALL = "tt(partial(requests.get, f'{API_BASE_URL}/x'), headers=_auth_headers())"
_IMPORT = "from asyncio import to_thread as tt\n"
_IMPORT_THREADS = "from asyncio.threads import to_thread as tt\n"

#: ``(source, is a hop)``; ``<CALL>`` is where ``_HOP_CALL`` goes. Shared with the other readers.
ALIAS_SOURCES = {
    "imported-at-module-level": (_IMPORT + "async def f():\n    <CALL>\n", True),
    "imported-from-asyncio.threads": (_IMPORT_THREADS + "async def f():\n    <CALL>\n", True),
    "imported-in-a-top-level-if": (
        "if True:\n    " + _IMPORT + "async def f():\n    <CALL>\n",
        True,
    ),
    "imported-in-a-top-level-try": (
        "try:\n    " + _IMPORT + "except ImportError:\n    pass\nasync def f():\n    <CALL>\n",
        True,
    ),
    "imported-in-top-level-with-for-while-and-match": (
        "with ctx():\n    "
        + _IMPORT
        + "for i in xs:\n    "
        + _IMPORT
        + "while flag:\n    "
        + _IMPORT
        + "match x:\n    case _:\n        "
        + _IMPORT
        + "async def f():\n    <CALL>\n",
        True,
    ),
    "imported-twice-the-same-way": (
        "if flag:\n    "
        + _IMPORT
        + "else:\n    "
        + _IMPORT_THREADS
        + "async def f():\n    <CALL>\n",
        True,
    ),
    "used-in-a-method-a-lambda-and-a-comprehension": (
        _IMPORT
        + "class C:\n    async def m(self, xs):\n        <CALL>\n"
        + "        return [lambda: <CALL> for x in xs]\n",
        True,
    ),
    # Bound anywhere else too: not a hop anywhere, one source per kind of binding.
    "assigned-again": (_IMPORT + "tt = other\nasync def f():\n    <CALL>\n", False),
    "reassigned-in-a-function": (_IMPORT + "async def f():\n    tt = other\n    <CALL>\n", False),
    "deleted": (_IMPORT + "del tt\nasync def f():\n    <CALL>\n", False),
    "augmented": (_IMPORT + "tt += 1\nasync def f():\n    <CALL>\n", False),
    "a-for-target": (_IMPORT + "for tt in runners:\n    pass\nasync def f():\n    <CALL>\n", False),
    "a-with-target": (
        _IMPORT + "with opened() as tt:\n    pass\nasync def f():\n    <CALL>\n",
        False,
    ),
    "a-walrus": (_IMPORT + "(tt := other)\nasync def f():\n    <CALL>\n", False),
    "a-comprehension-target": (
        _IMPORT + "async def f(xs):\n    return [<CALL> for tt in xs]\n",
        False,
    ),
    "a-parameter": (_IMPORT + "async def f(tt):\n    <CALL>\n", False),
    "a-keyword-only-parameter": (_IMPORT + "async def f(*, tt=None):\n    <CALL>\n", False),
    "a-lambda-parameter": (_IMPORT + "g = lambda tt: <CALL>\n", False),
    "a-def-named-like-it": (_IMPORT + "def tt():\n    pass\nasync def f():\n    <CALL>\n", False),
    "a-class-named-like-it": (
        _IMPORT + "class tt:\n    pass\nasync def f():\n    <CALL>\n",
        False,
    ),
    "an-except-as": (
        _IMPORT + "try:\n    pass\nexcept E as tt:\n    pass\nasync def f():\n    <CALL>\n",
        False,
    ),
    "a-match-capture": (
        _IMPORT + "match x:\n    case tt:\n        pass\nasync def f():\n    <CALL>\n",
        False,
    ),
    "a-global-declaration": (_IMPORT + "async def f():\n    global tt\n    <CALL>\n", False),
    "a-nonlocal-declaration": (
        _IMPORT + "async def f():\n    async def g():\n        nonlocal tt\n    <CALL>\n",
        False,
    ),
    "another-import-of-the-name": (
        _IMPORT + "from elsewhere import runner as tt\nasync def f():\n    <CALL>\n",
        False,
    ),
    "a-plain-import-of-the-name": (_IMPORT + "import tt\nasync def f():\n    <CALL>\n", False),
    "also-imported-inside-a-function": (
        _IMPORT
        + "async def g():\n    from asyncio import to_thread as tt\nasync def f():\n    <CALL>\n",
        False,
    ),
    # Shapes from the reviews of earlier versions that read more, each of which could hide a violation.
    "same-named-methods-in-two-classes": (
        _IMPORT
        + "class A:\n    async def f(self):\n        tt = asyncio.to_thread\n"
        + "class B:\n    async def f(self):\n        <CALL>\n",
        False,
    ),
    "a-decorator-while-the-body-binds-it": (
        _IMPORT + "@<CALL>\nasync def f():\n    tt = other\n",
        False,
    ),
    "a-default-value-while-the-body-binds-it": (
        _IMPORT + "async def f(x=<CALL>):\n    tt = other\n",
        False,
    ),
    # Not the standard library's asyncio: a relative import.
    "a-relative-import": (
        "from .asyncio import to_thread as tt\nasync def f():\n    <CALL>\n",
        False,
    ),
    "a-relative-import-beside-the-real-one": (
        "if flag:\n    "
        + _IMPORT
        + "else:\n    from .asyncio import to_thread as tt\nasync def f():\n    <CALL>\n",
        False,
    ),
    "a-relative-import-of-asyncio.threads": (
        "from ..asyncio.threads import to_thread as tt\nasync def f():\n    <CALL>\n",
        False,
    ),
    # Not imported at module level at all.
    "imported-only-inside-a-function": (
        "async def g():\n    from asyncio import to_thread as tt\nasync def f():\n    <CALL>\n",
        False,
    ),
    "imported-only-inside-a-class": (
        "class C:\n    from asyncio import to_thread as tt\nasync def f():\n    <CALL>\n",
        False,
    ),
    "assigned-at-module-level": (
        "import asyncio\ntt = asyncio.to_thread\nasync def f():\n    <CALL>\n",
        False,
    ),
    "assigned-from-the-bare-name": (
        "from asyncio import to_thread\ntt = to_thread\nasync def f():\n    <CALL>\n",
        False,
    ),
    "hop-assigned-in-a-function": (
        "import asyncio\nasync def f():\n    tt = asyncio.to_thread\n    <CALL>\n",
        False,
    ),
}


def alias_source(name: str, call: str) -> tuple[str, bool]:
    """``(a module whose call is made through tt, whether tt is a hop in it)``."""
    source, is_hop = ALIAS_SOURCES[name]
    return source.replace("<CALL>", call), is_hop


#: What each reader other than the census runs. They only read the alias through the census, so one
#: hop (imported from ``asyncio.threads``, which is also its wiring) and two sources that are not
#: are enough; the rule itself is tested over the whole table, in the census.
READER_ALIAS_SOURCES = (
    "imported-from-asyncio.threads",
    "a-parameter",
    "imported-only-inside-a-function",
)


def test_the_alias_table_has_no_duplicate_key():
    """A dict literal keeps the last of two equal keys and says nothing, which once dropped a case."""
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    table = next(
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "ALIAS_SOURCES" for t in node.targets)
    )
    keys = [key.value for key in table.keys]
    assert len(keys) == len(set(keys)) == len(ALIAS_SOURCES), sorted(
        key for key in set(keys) if keys.count(key) > 1
    )


def test_what_the_readers_run_is_in_the_table_and_has_a_hop_and_a_non_hop():
    assert set(READER_ALIAS_SOURCES) <= set(ALIAS_SOURCES)
    assert {ALIAS_SOURCES[name][1] for name in READER_ALIAS_SOURCES} == {True, False}


@pytest.mark.parametrize("name", ALIAS_SOURCES)
def test_an_alias_is_a_hop_only_if_it_is_imported_at_module_level_and_bound_nowhere_else(name):
    """``from asyncio.threads import to_thread as tt`` is read too: with that import form removed
    from ``_to_thread_aliases`` its source is not a hop, and the first assertion fails."""
    source, is_hop = alias_source(name, _HOP_CALL)
    found = [v.split(": ", 1)[1] for v in _snippet_violations(source)]
    assert found == ([] if is_hop else [_NO_HEADERS]), (name, found)


@pytest.mark.parametrize("name", ALIAS_SOURCES)
def test_the_aliases_of_a_module_are_the_names_it_reads_as_hops(name):
    source, is_hop = alias_source(name, _HOP_CALL)
    aliases = _to_thread_aliases(ast.parse(source))
    assert aliases == ({"tt"} if is_hop else set()), (name, aliases)


def test_an_alias_spelled_like_a_bare_hop_is_not_an_alias():
    """``to_thread`` and ``_long_to_thread`` are read by name, so ``_to_thread_aliases`` leaves
    them out however they are imported."""
    tree = ast.parse(
        "from asyncio import to_thread as to_thread\n"
        "from asyncio import to_thread as _long_to_thread\n"
        "from asyncio import to_thread as tt\n"
    )
    assert _to_thread_aliases(tree) == {"tt"}


@pytest.mark.parametrize(
    ("prelude", "call"),
    [
        # What ``_to_thread_aliases`` documents as NOT seen. Pinned so that reading one of them
        # later is a deliberate change to that docstring and to these cases.
        pytest.param(
            "import asyncio, functools\ntt = functools.partial(asyncio.to_thread)\n",
            "await tt(requests.get, f'{API_BASE_URL}/x')",
            id="partial-of-a-hop",
        ),
        pytest.param(
            "import asyncio\ntt = asyncio.to_thread if flag else None\n",
            "await tt(requests.get, f'{API_BASE_URL}/x')",
            id="conditional",
        ),
        pytest.param(
            "import asyncio\ntt, other = asyncio.to_thread, 1\n",
            "await tt(requests.get, f'{API_BASE_URL}/x')",
            id="tuple-target",
        ),
        pytest.param(
            "import asyncio\nholder.tt = asyncio.to_thread\n",
            "await holder.tt(requests.get, f'{API_BASE_URL}/x')",
            id="attribute-target",
        ),
        pytest.param(
            "import asyncio\n(tt := asyncio.to_thread)\n",
            "await tt(requests.get, f'{API_BASE_URL}/x')",
            id="walrus",
        ),
        pytest.param(
            "import asyncio\ntt = getattr(asyncio, 'to_thread')\n",
            "await tt(requests.get, f'{API_BASE_URL}/x')",
            id="getattr",
        ),
        pytest.param(
            "loop = None\nrie = loop.run_in_executor\n",
            "await rie(None, requests.get, f'{API_BASE_URL}/x')",
            id="run_in_executor-bound-to-a-name",
        ),
        pytest.param("", "await executor.submit(requests.get, f'{API_BASE_URL}/x')", id="submit"),
        pytest.param(
            "", "loop.call_soon_threadsafe(requests.get, f'{API_BASE_URL}/x')", id="threadsafe"
        ),
        pytest.param(
            "",
            "threading.Thread(target=requests.get, args=(f'{API_BASE_URL}/x',)).start()",
            id="thread",
        ),
        pytest.param(
            "", "await anyio.to_thread.run_sync(requests.get, f'{API_BASE_URL}/x')", id="anyio"
        ),
        pytest.param(
            "", "await hop(requests.get, f'{API_BASE_URL}/x')", id="a-hop-passed-in-as-an-argument"
        ),
    ],
)
def test_the_census_does_not_read_a_hop_it_does_not_document_as_seen(prelude: str, call: str):
    found = _snippet_violations(f"{prelude}async def f(hop=None):\n    {call}\n")
    assert found == [], (prelude, call, found)


@pytest.mark.parametrize(
    "call",
    [
        pytest.param("asyncio.to_thread(lambda: requests.get(url))", id="a-lambda"),
        pytest.param("asyncio.to_thread(make())", id="a-call"),
        pytest.param(
            "asyncio.to_thread(partial(partial(requests.get, url)))", id="partial-of-a-partial"
        ),
        pytest.param("asyncio.to_thread(requests.get(url))", id="the-result-of-a-request"),
    ],
)
def test_a_callable_that_is_not_named_is_not_read_as_a_call_through_a_hop(call: str):
    """The census still sees a request inside the lambda or the inner partial, on its own; what
    ``_call_through_a_hop`` does not do is read the hop as making one."""
    node = ast.parse(call).body[0].value
    assert _call_through_a_hop(node) is None, call


def test_the_callee_of_a_to_thread_call_is_one_definition():
    names = frozenset({"tt"})
    for source in (
        "asyncio.to_thread(f)",
        "x.to_thread(f)",
        "to_thread(f)",
        "_long_to_thread(f)",
        "tt(f)",
    ):
        func = ast.parse(source).body[0].value.func
        assert _is_to_thread_callee(func, names), source
    for source in ("sleep(f)", "x.run_in_executor(f)", "tt(f)"):
        func = ast.parse(source).body[0].value.func
        assert not _is_to_thread_callee(func), source  # no alias given: tt is not a hop
