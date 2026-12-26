"""Contracts of ``test._support.src_ast``, the shared parse cache for ``src/`` walkers."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
from test._support import src_ast

#: The guard modules that walk the shared trees at import time, to build their
#: parametrize lists. Importing them is what runs those walks. This catches a
#: mutation in import-time code only: walks that run inside test functions
#: (``callsite_lint``'s rules, the bearer census's ``_violations``) are not
#: exercised here. ``test_http_only_boundary`` is absent: it still parses inline
#: rather than through this cache (it could use it; it has not been moved).
WALKERS = (
    "test.test_bearer_call_site_census",
    "test.test_launch_path_invariant",
    "test.test_mcp_identity_writers",
)

#: Files every walker above visits; small enough to re-parse here.
PROBES = (
    "utils/mcp_resolution.py",
    "providers/copilot_cli.py",
    "mcp_server/server.py",
)


def test_files_under_src_are_parsed_once():
    path = src_ast.PACKAGE_ROOT / PROBES[0]
    assert src_ast.parse_file(path) is src_ast.parse_file(path)
    assert src_ast.read_source(path) == path.read_text(encoding="utf-8")


def test_files_outside_src_are_never_cached(tmp_path: Path):
    """A fixture may rewrite a file between parses; it must see the new text."""
    path = tmp_path / "mod.py"
    path.write_text("A = 1\n", encoding="utf-8")
    first = src_ast.parse_file(path)
    path.write_text("B = 2\n", encoding="utf-8")
    second = src_ast.parse_file(path)
    assert first is not second
    assert src_ast.read_source(path) == "B = 2\n"
    assert isinstance(second.body[0], ast.Assign)
    assert second.body[0].targets[0].id == "B"  # type: ignore[attr-defined]


def test_walkers_leave_the_shared_trees_unmodified():
    """The trees are shared, so a walker that mutated one would corrupt the rest."""
    for name in WALKERS:
        importlib.import_module(name)
    for rel in PROBES:
        path = src_ast.PACKAGE_ROOT / rel
        fresh = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        cached = src_ast.parse_file(path)
        assert ast.dump(cached, include_attributes=True) == ast.dump(
            fresh, include_attributes=True
        ), rel
