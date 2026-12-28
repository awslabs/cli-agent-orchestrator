"""The Kiro Crew entry point follows the shared package's rules (no shell, no eval, 3.11, 100 cols)."""

from __future__ import annotations

import ast
from pathlib import Path

import cao_shelf_support as sup

APP_BACKEND = sorted((Path(__file__).resolve().parents[1] / "backend").rglob("*.py"))


def test_the_entry_point_is_scanned() -> None:
    assert [p.name for p in APP_BACKEND] == ["server.py"]


def test_the_app_backend_has_no_shell_no_eval_no_dynamic_import() -> None:
    for path in APP_BACKEND:
        sup.assert_no_shell_no_eval_no_dynamic_import(path)


def test_the_app_backend_is_python_311_and_100_columns() -> None:
    for path in APP_BACKEND:
        ast.parse(path.read_text(), filename=str(path), feature_version=(3, 11))
        for number, line in enumerate(path.read_text().splitlines(), 1):
            assert len(line) <= 100, f"{path.name}:{number}"
