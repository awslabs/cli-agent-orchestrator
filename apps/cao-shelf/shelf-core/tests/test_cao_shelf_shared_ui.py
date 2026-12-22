"""The shared UI sources must import only allowed specifiers."""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

SHARED_UI = Path(__file__).resolve().parents[1] / "ui"
SOURCE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")

ALLOWED_SPECIFIERS = re.compile(
    r"^(?:"
    r"\./|\.\./|"  # relative (a prefix)
    r"shelf-core-ui/|"  # the build alias (a prefix)
    r"react$|react/jsx-runtime$"  # exactly these two, so react-dom or reactive-x is refused
    r")"
)

# Finds module specifiers in all JS/TS import forms.  Covers:
#   static:    import … from 'x'  /  import 'x'  /  export … from 'x'
#   dynamic:   import('x')  /  import(`x`)
#   require:   require('x')
# The alternation is DOTALL-safe (no unanchored .*); multiline imports with
# a linebreak before the specifier are matched by [\s\S] where needed.
_IMPORT_RE = re.compile(
    r"(?:"
    # static import/export … from …
    r"(?:^|[\s;,{}])(?:import|export)[\s\S]*?\bfrom\s*"
    # side-effect import …
    r"|(?:^|[\s;])import\s*"
    # dynamic import(…)
    r"|(?:^|[\s;=(,])import\s*\(\s*"
    # require(…)
    r"|(?:^|[\s;=(,])require\s*\(\s*" r")"
    # the specifier: a string literal (single, double or backtick)
    r"""(?P<q>['"`])(?P<spec>[^'"`\n]+?)(?P=q)""",
    re.MULTILINE,
)

# dynamic import whose argument is not a plain string literal (template with expressions)
_DYN_TEMPLATE_RE = re.compile(
    r"(?:^|[\s;=(,])import\s*\(\s*`[^`]*\$\{",
    re.MULTILINE,
)


class Violation(NamedTuple):
    file: str
    line: int
    text: str


def _line_of(source: str, offset: int) -> int:
    return source.count("\n", 0, offset) + 1


def scan_imports(source: str, filename: str = "<input>") -> list[Violation]:
    violations: list[Violation] = []
    for m in _DYN_TEMPLATE_RE.finditer(source):
        ln = _line_of(source, m.start())
        violations.append(Violation(filename, ln, source.splitlines()[ln - 1].strip()))
    for m in _IMPORT_RE.finditer(source):
        spec = m.group("spec")
        if not ALLOWED_SPECIFIERS.match(spec):
            ln = _line_of(source, m.start())
            violations.append(Violation(filename, ln, source.splitlines()[ln - 1].strip()))
    return violations


# ---------------------------------------------------------------------------
# File scan test
# ---------------------------------------------------------------------------


def test_no_disallowed_imports_in_shared_ui() -> None:
    violations: list[str] = []
    for path in sorted(SHARED_UI.rglob("*")):
        if not path.is_file() or path.suffix not in SOURCE_SUFFIXES:
            continue
        source = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(SHARED_UI))
        for v in scan_imports(source, rel):
            violations.append(f"{v.file}:{v.line}: {v.text}")
    assert violations == [], "shelf-core/ui/ must import only allowed specifiers:\n" + "\n".join(
        violations
    )


# ---------------------------------------------------------------------------
# Scanner unit tests
# ---------------------------------------------------------------------------

_SHOULD_REFUSE = [
    # static named import
    ("import { useAppApi } from '@kirocrew/app-sdk'", "@kirocrew/app-sdk"),
    # static side-effect import
    ("import '@kirocrew/app-sdk/ui'", "@kirocrew/app-sdk/ui"),
    # export from
    ("export { Btn } from '@kirocrew/app-sdk/ui'", "@kirocrew/app-sdk/ui"),
    # export type from
    ("export type { Foo } from '@tanstack/react-query'", "@tanstack/react-query"),
    # dynamic import
    ("import('@kirocrew/app-sdk')", "@kirocrew/app-sdk"),
    # require
    ("require('@kirocrew/app-sdk')", "@kirocrew/app-sdk"),
    # no whitespace
    ("import{X}from'@kirocrew/app-sdk'", "@kirocrew/app-sdk"),
    # multiline
    ("import {\n  X\n} from '@hermes/plugin-sdk'", "@hermes/plugin-sdk"),
    # lucide-react
    ("import { Icon } from 'lucide-react'", "lucide-react"),
    # @hermes/plugin-sdk
    ("import { ctx } from '@hermes/plugin-sdk'", "@hermes/plugin-sdk"),
    # names that start with "react" but are other packages
    ("import { createRoot } from 'react-dom/client'", "react-dom/client"),
    ("import type { FC } from 'react-dom'", "react-dom"),
    ("import x from 'reactive-x'", "reactive-x"),
    # a multiline module string after `from`
    ("import def, { a } from\n  'lodash'", "lodash"),
]

_SHOULD_ALLOW = [
    # relative import
    "import { foo } from './bar'",
    # react
    "import React from 'react'",
    # react/jsx-runtime
    "import { jsx } from 'react/jsx-runtime'",
    # shelf-core-ui alias
    "import { fmtAge } from 'shelf-core-ui/format'",
    # a string that looks like a specifier but is not an import
    "const x = '@kirocrew/app-sdk'",
    # an object property
    "{ name: '@kirocrew/app-sdk' }",
]

_SHOULD_REFUSE_DYN_TEMPLATE = [
    "import(`@kirocrew/${name}`)",
]


def test_scanner_refuses_disallowed_imports() -> None:
    for source, spec in _SHOULD_REFUSE:
        vs = scan_imports(source)
        assert len(vs) > 0, f"scanner should refuse {spec!r} in: {source!r}"


def test_scanner_allows_safe_imports() -> None:
    for source in _SHOULD_ALLOW:
        vs = scan_imports(source)
        assert vs == [], f"scanner should allow: {source!r}, got {vs}"


def test_scanner_refuses_dynamic_template_imports() -> None:
    for source in _SHOULD_REFUSE_DYN_TEMPLATE:
        vs = scan_imports(source)
        assert len(vs) > 0, f"scanner should refuse dynamic template: {source!r}"
