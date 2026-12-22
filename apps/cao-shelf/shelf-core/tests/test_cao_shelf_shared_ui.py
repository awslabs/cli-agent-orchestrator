"""The shared UI sources must not import host-bound packages."""

from __future__ import annotations

import re
from pathlib import Path

SHARED_UI = Path(__file__).resolve().parents[1] / "ui"
BANNED = re.compile(r"""(?:from|import)\s+['"](?:@kirocrew/|lucide-react|@tanstack/)""")
SOURCE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")


def test_no_host_sdk_imports_in_shared_ui() -> None:
    violations: list[str] = []
    for path in sorted(SHARED_UI.rglob("*")):
        if not path.is_file() or path.suffix not in SOURCE_SUFFIXES:
            continue
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if BANNED.search(line):
                violations.append(f"{path.relative_to(SHARED_UI)}:{i}: {line.strip()}")
    assert violations == [], (
        "shelf-core/ui/ must not import host-bound packages:\n" + "\n".join(violations)
    )
