"""The local API bearer is paired only with URLs built on ``API_BASE_URL`` (#822).

``CAO_AUTH_LOCAL_TOKEN`` authenticates the client->API hop on THIS node. There
are several ``_auth_headers()`` helpers (one per module, so each module's tests
patch its own ``get_local_bearer``) and one shared decision, ``_is_local_api``,
behind the ``_auth_headers_for(base_url)`` companions. That is a convention,
and a convention does not stop the next remote-capable call site from writing
``requests.get(f"{base_url}...", headers=_auth_headers() or None)`` with a
``base_url`` that came from ``target_host``, which is exactly how the bearer
reached other hosts before.

So this test walks every ``requests.<verb>(...)`` call under ``src/`` with an
AST, the same way ``test_http_only_boundary.py`` polices imports, and fails
when an UNSCOPED helper is paired with a URL whose first component is not the
``API_BASE_URL`` name. A URL that starts with anything else must use
``_auth_headers_for(...)`` (any module's), send no ``headers``, or send headers
that do not come from a bearer helper.
"""

import ast
from pathlib import Path
from test.test_bearer_call_site_census import READER_ALIAS_SOURCES, _requests_calls, alias_source

import pytest

# What a request looks like through a thread hop, ``functools.partial`` or ``run_in_executor`` is
# read by the census's view (``_requests_calls``), which the workflow-auth guard and the
# create-timeout scanner also use; the launch guard reads the call that view is built on
# (``_call_through_a_hop``). So they all agree on it, and a new shape is taught to one place.
SRC = Path(__file__).resolve().parents[1] / "src" / "cli_agent_orchestrator"
UNSCOPED = {"_auth_headers"}
SCOPED = {"_auth_headers_for", "_inbox_headers"}


def _called_names(expr: ast.AST):
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Call):
            f = sub.func
            if isinstance(f, ast.Name):
                yield f.id
            elif isinstance(f, ast.Attribute):
                yield f.attr


def _url_starts_with_api_base(url: ast.AST) -> bool:
    """True when the URL literally begins with ``API_BASE_URL`` (f-string or concat)."""
    if isinstance(url, ast.JoinedStr) and url.values:
        first = url.values[0]
        return isinstance(first, ast.FormattedValue) and _is_api_base_name(first.value)
    if isinstance(url, ast.BinOp) and isinstance(url.op, ast.Add):
        return _url_starts_with_api_base(url.left) or _is_api_base_name(url.left)
    return _is_api_base_name(url)


def _is_api_base_name(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == "API_BASE_URL") or (
        isinstance(node, ast.Attribute) and node.attr == "API_BASE_URL"
    )


def _url_argument(node: ast.Call):
    """The URL expression: ``requests.<verb>(url, ...)`` or ``requests.request(method, url, ...)``."""
    for kw in node.keywords:
        if kw.arg == "url":
            return kw.value
    index = 1 if isinstance(node.func, ast.Attribute) and node.func.attr == "request" else 0
    return node.args[index] if len(node.args) > index else None


def _tree_violations(tree: ast.AST, rel: Path | str):
    """The rule over one parsed module; ``_violations`` runs it over every file in ``src/``.

    Split out so the self-tests below can run the real rule on a synthetic module.
    """
    for node, call in _requests_calls(tree):
        headers = next((kw.value for kw in call.keywords if kw.arg == "headers"), None)
        if headers is None:
            continue
        names = set(_called_names(headers))
        if not (names & UNSCOPED) or (names & SCOPED):
            continue
        url = _url_argument(call)
        if url is None or not _url_starts_with_api_base(url):
            yield f"{rel}:{node.lineno}: unscoped bearer helper on a URL not built on API_BASE_URL"


def _violations():
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        yield from _tree_violations(tree, path.relative_to(SRC.parent.parent))


def test_unscoped_bearer_helpers_only_reach_the_local_api():
    violations = list(_violations())
    assert violations == [], "\n" + "\n".join(violations)


def test_the_guard_sees_the_known_remote_capable_sites():
    """Sanity: the walker must find the sites this rule exists for, or a refactor
    that renamed ``requests`` (``import requests as r``) would silence it."""
    seen = set()
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for _node, call in _requests_calls(tree):
            headers = next((kw.value for kw in call.keywords if kw.arg == "headers"), None)
            if headers is not None and set(_called_names(headers)) & SCOPED:
                seen.add(path.name)
    assert {"orchestration.py", "server.py"} <= seen, seen


_THREADED_PRELUDE = "import asyncio\nimport requests\nAPI_BASE_URL = 'http://x'\n"


def _snippet_violations(body: str) -> list[str]:
    """Run this guard's own per-module rule, the one the real scan uses, on ``body``."""
    return list(_tree_violations(ast.parse(_THREADED_PRELUDE + body), "snippet.py"))


def test_the_guard_catches_the_wrong_scope_header_on_a_threaded_hop():
    """The local bearer must not ride a ``to_thread`` hop to a URL not built on API_BASE_URL."""
    found = _snippet_violations(
        "async def f(base_url):\n"
        "    return await asyncio.to_thread(\n"
        "        requests.get, f'{base_url}/x', headers=_auth_headers() or None, timeout=5\n"
        "    )\n"
    )
    assert found == [
        "snippet.py:5: unscoped bearer helper on a URL not built on API_BASE_URL"
    ], "the guard no longer sees asyncio.to_thread(requests.get, ...) hops"


def test_the_guard_accepts_correctly_scoped_threaded_hops():
    """Controls: the local API with the unscoped helper, and a remote URL with the scoped one."""
    assert (
        _snippet_violations(
            "async def f(base_url):\n"
            "    await asyncio.to_thread(\n"
            "        requests.get, f'{API_BASE_URL}/x', headers=_auth_headers(), timeout=5\n"
            "    )\n"
            "    await asyncio.to_thread(\n"
            "        requests.get, f'{base_url}/y', headers=_auth_headers_for(base_url), timeout=5\n"
            "    )\n"
        )
        == []
    )


def test_the_guard_skips_a_threaded_hop_with_no_headers_by_design():
    """No ``headers=`` leaks no token, so this guard is silent; the census owns that case."""
    assert (
        _snippet_violations(
            "async def f(base_url):\n"
            "    await asyncio.to_thread(requests.get, f'{base_url}/x', timeout=5)\n"
        )
        == []
    )


def test_the_guard_catches_the_wrong_scope_header_on_a_long_call_hop():
    """Same for ``_long_to_thread``, the helper for the dedicated long-call pool."""
    found = _snippet_violations(
        "async def f(base_url):\n"
        "    return await _long_to_thread(\n"
        "        requests.post, f'{base_url}/x', headers=_auth_headers() or None, timeout=5\n"
        "    )\n"
    )
    assert found == [
        "snippet.py:5: unscoped bearer helper on a URL not built on API_BASE_URL"
    ], "the guard no longer sees _long_to_thread(requests.post, ...) hops"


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
    return f"{prefix}async def f(loop, base_url):\n    {call}\n"


@pytest.mark.parametrize("spelling", _PARTIAL_SPELLINGS)
@pytest.mark.parametrize("shape", _PARTIAL_HOPS)
def test_the_guard_catches_the_wrong_scope_header_in_a_partial(shape: str, spelling: str):
    found = _snippet_violations(
        _partial_snippet(shape, spelling, "f'{base_url}/x', headers=_auth_headers() or None")
    )
    assert found == [
        "snippet.py:6: unscoped bearer helper on a URL not built on API_BASE_URL"
    ], f"the guard no longer sees {spelling}(requests.get, ...) ({shape})"


@pytest.mark.parametrize("spelling", _PARTIAL_SPELLINGS)
@pytest.mark.parametrize("shape", _PARTIAL_HOPS)
def test_the_guard_accepts_correctly_scoped_partials(shape: str, spelling: str):
    """Controls: the local API with the unscoped helper, a remote URL with the scoped one."""
    local = _partial_snippet(shape, spelling, "f'{API_BASE_URL}/x', headers=_auth_headers()")
    remote = _partial_snippet(
        shape, spelling, "f'{base_url}/y', headers=_auth_headers_for(base_url)"
    )
    assert _snippet_violations(local) == []
    assert _snippet_violations(remote) == []


@pytest.mark.parametrize("shape", ["to_thread", "long_to_thread"])
def test_the_guard_adds_what_the_hop_passes_to_what_the_partial_binds(shape: str):
    """The header may be bound in the partial while the URL comes from the hop, and the reverse."""
    hop = "asyncio.to_thread" if shape == "to_thread" else "_long_to_thread"
    header_in_hop = (
        "from functools import partial\n"
        "async def f(base_url):\n"
        f"    await {hop}(partial(requests.get, f'{{base_url}}/x'), headers=_auth_headers())\n"
    )
    url_in_hop = (
        "from functools import partial\n"
        "async def f(base_url):\n"
        f"    await {hop}(partial(requests.get, headers=_auth_headers()), f'{{base_url}}/x')\n"
    )
    for body in (header_in_hop, url_in_hop):
        assert _snippet_violations(body) == [
            "snippet.py:6: unscoped bearer helper on a URL not built on API_BASE_URL"
        ], body


def test_the_guard_ignores_a_partial_that_is_not_a_request():
    """A partial of anything but a ``requests`` verb is not a request, whatever it is given."""
    assert (
        _snippet_violations(
            "import functools\n"
            "from functools import partial\n"
            "async def f(loop, send, base_url):\n"
            "    h = _auth_headers()\n"
            "    await asyncio.to_thread(partial(send, f'{base_url}/x', headers=h), 1)\n"
            "    await _long_to_thread(functools.partial(print, f'{base_url}/x', headers=h))\n"
            "    await loop.run_in_executor(None, partial(send, headers=_auth_headers()))\n"
            "    job = partial(send, f'{base_url}/x', headers=_auth_headers())\n"
        )
        == []
    )


@pytest.mark.parametrize("shape", ["to_thread", "long_to_thread"])
def test_the_guard_reads_the_keyword_the_hop_passes_over_the_one_the_partial_binds(shape: str):
    """``partial`` calls with a keyword given at call time replace the one it binds, so the hop's wins."""
    hop = "asyncio.to_thread" if shape == "to_thread" else "_long_to_thread"

    def body(partial_headers: str, hop_headers: str) -> str:
        return (
            "from functools import partial\n"
            "async def f(base_url):\n"
            f"    await {hop}(partial(requests.get, f'{{base_url}}/x', headers={partial_headers}),"
            f" headers={hop_headers})\n"
        )

    # The scoped header bound in the partial is replaced by the unscoped one: the leak.
    found = _snippet_violations(body("_auth_headers_for(base_url)", "_auth_headers()"))
    assert found == [
        "snippet.py:6: unscoped bearer helper on a URL not built on API_BASE_URL"
    ], found
    # And the reverse: the unscoped one in the partial is replaced by the scoped one.
    assert _snippet_violations(body("_auth_headers()", "_auth_headers_for(base_url)")) == []


@pytest.mark.parametrize("shape", ["to_thread", "long_to_thread"])
def test_the_guard_reads_the_url_the_hop_passes_over_the_one_the_partial_binds(shape: str):
    hop = "asyncio.to_thread" if shape == "to_thread" else "_long_to_thread"

    def body(partial_url: str, hop_url: str) -> str:
        return (
            "from functools import partial\n"
            "async def f(base_url):\n"
            f"    await {hop}(partial(requests.get, url={partial_url}, headers=_auth_headers()),"
            f" url={hop_url})\n"
        )

    # The URL that is used is another node's, with the unscoped bearer.
    found = _snippet_violations(body("f'{API_BASE_URL}/x'", "f'{base_url}/x'"))
    assert found == [
        "snippet.py:6: unscoped bearer helper on a URL not built on API_BASE_URL"
    ], found
    # The URL that is used is the local API's.
    assert _snippet_violations(body("f'{base_url}/x'", "f'{API_BASE_URL}/x'")) == []


def test_the_guard_catches_the_wrong_scope_header_on_an_aliased_to_thread():
    """``from asyncio import to_thread as tt`` is the same hop, bare or around a partial."""
    prelude = "from asyncio import to_thread as tt\nfrom functools import partial\n"
    for call in (
        "tt(requests.get, f'{base_url}/x', headers=_auth_headers() or None, timeout=5)",
        "tt(partial(requests.get, f'{base_url}/x', headers=_auth_headers() or None))",
        "tt(partial(requests.get, f'{base_url}/x'), headers=_auth_headers() or None)",
    ):
        found = list(
            _tree_violations(
                ast.parse(f"{prelude}async def f(base_url):\n    return await {call}\n"),
                "snippet.py",
            )
        )
        assert found == [
            "snippet.py:4: unscoped bearer helper on a URL not built on API_BASE_URL"
        ], call


@pytest.mark.parametrize("name", READER_ALIAS_SOURCES)
def test_the_guard_reads_a_hop_alias_through_the_census(name: str):
    """The scoped header the hop passes replaces the unscoped one the partial binds, but only if the
    alias is a hop (``_to_thread_aliases``); otherwise the partial is the request, and is reported.
    """
    call = (
        "tt(partial(requests.get, f'{base_url}/x', headers=_auth_headers()), "
        "headers=_auth_headers_for(base_url))"
    )
    source, is_hop = alias_source(name, call)
    found = list(_tree_violations(ast.parse(source), "snippet.py"))
    if is_hop:
        assert found == [], (name, found)
    else:
        assert len(found) == 1 and "unscoped bearer helper" in found[0], (name, found)
