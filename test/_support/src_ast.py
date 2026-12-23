"""One shared, cached ``ast.parse`` per source file for the ``src/`` walkers.

Several guard tests build their parametrize lists by parsing every module under
``src/cli_agent_orchestrator`` at import time. Each one used to parse the whole
tree itself, so collection paid for the same ~360 parses four or five times per
xdist worker (about 2.7 s each time, measured locally). Routing them through
:func:`parse_file` makes that one parse per file per process.

``test/test_http_only_boundary.py`` does not use this: it is owned in
``.github/CODEOWNERS``, and routing its input through an unowned helper would
let an edit here weaken that gate without the owners' review. Keep owned gates
parsing inline.

The trees are shared between callers, so treat them as read-only. Nothing that
uses this module mutates a node; a walker that needs to (``.parent`` links,
``NodeTransformer``) must parse its own copy instead.
"""

from __future__ import annotations

import ast
from functools import lru_cache
from pathlib import Path
from typing import Tuple

import cli_agent_orchestrator

#: Root of the package the walkers scan.
PACKAGE_ROOT = Path(cli_agent_orchestrator.__file__).resolve().parent

#: Files under here are cached: ``src/`` in a checkout, holding both
#: ``cli_agent_orchestrator`` and ``cao_workflow``.
CACHE_ROOT = PACKAGE_ROOT.parent


@lru_cache(maxsize=None)
def _read_and_parse(path: Path) -> Tuple[str, ast.Module]:
    text = path.read_text(encoding="utf-8")
    return text, ast.parse(text, filename=str(path))


def _load(path: Path) -> Tuple[str, ast.Module]:
    resolved = Path(path).resolve()
    if resolved.is_relative_to(CACHE_ROOT):
        return _read_and_parse(resolved)
    # Outside src/ (a test's tmp_path fixture tree, say) the file may be
    # rewritten between calls, so never serve it from the cache.
    return _read_and_parse.__wrapped__(resolved)


def read_source(path: Path) -> str:
    """The file's text; read once per process for files under ``src/``."""
    return _load(path)[0]


def parse_file(path: Path) -> ast.Module:
    """The file's module AST; parsed once per process for files under ``src/``.

    Read-only: see the module docstring.

    Raises:
        SyntaxError: If the file does not parse. Guards must not skip it.
    """
    return _load(path)[1]
