"""The shared UI sources must not import host-bound packages."""

from __future__ import annotations

import re
from pathlib import Path

SHARED_UI = Path(__file__).resolve().parents[1] / "ui"

_HOSTS = r"@kirocrew/|lucide-react|@tanstack/"
BANNED = re.compile(
    r"(?:"
    r"(?:from|import)\s+['\"]"  # import '…' / from '…'
    r"|import\s*\(\s*['\"]"  # import('…')
    r"|require\s*\(\s*['\"]"  # require('…')
    r"|export\s+.*\s+from\s+['\"]"  # export … from '…'
    rf")(?:{_HOSTS})"
)
SOURCE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")


def test_no_host_sdk_imports_in_shared_ui() -> None:
    violations: list[str] = []
    for path in sorted(SHARED_UI.rglob("*")):
        if not path.is_file() or path.suffix not in SOURCE_SUFFIXES:
            continue
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if BANNED.search(line):
                violations.append(f"{path.relative_to(SHARED_UI)}:{i}: {line.strip()}")
    assert violations == [], "shelf-core/ui/ must not import host-bound packages:\n" + "\n".join(
        violations
    )


_SHOULD_MATCH = [
    "import { useAppApi } from '@kirocrew/app-sdk'",
    "import '@kirocrew/app-sdk/ui'",
    "from '@tanstack/react-query'",
    "import { Icon } from 'lucide-react'",
    "import('@kirocrew/app-sdk')",
    "require('@kirocrew/app-sdk')",
    "export { Btn } from '@kirocrew/app-sdk/ui'",
    "export type { Foo } from '@tanstack/react-query'",
]
_SHOULD_NOT_MATCH = [
    "import { fmtAge } from 'shelf-core-ui/format'",
    "import React from 'react'",
    "const x = '@kirocrew/app-sdk'",
]


def test_banned_regex_catches_all_import_forms() -> None:
    for line in _SHOULD_MATCH:
        assert BANNED.search(line), f"BANNED should match: {line!r}"
    for line in _SHOULD_NOT_MATCH:
        assert not BANNED.search(line), f"BANNED should NOT match: {line!r}"
