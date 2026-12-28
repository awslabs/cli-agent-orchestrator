"""The Hermes page (desktop/plugin.js) is built from hermes/ui/src and the shared shelf-core/ui/.
The committed inputs hash (desktop/.inputs-sha256) tells CI and install whether the committed
bundle is what those sources build. These tests run the Kiro Crew hasher the way the Hermes
build and its drift check call it."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

HERMES = Path(__file__).resolve().parents[1]
SHELF = HERMES.parent
HASHER = SHELF / "kiro-crew" / "ui" / "scripts" / "inputs_hash.py"
STAMP = "../desktop/.inputs-sha256"


def _check(ui: Path) -> int:
    return subprocess.run(
        [sys.executable, str(HASHER), "--stamp", STAMP, "--check", str(ui)],
        capture_output=True,
    ).returncode


def _copy_inputs(dst: Path) -> Path:
    """The hashed inputs at the same relative places: hermes/ui (src and config), the shared
    shelf-core/ui and the committed stamp."""
    ui = dst / "hermes" / "ui"
    shutil.copytree(HERMES / "ui" / "src", ui / "src")
    for name in ("package.json", "package-lock.json", "vite.config.ts", "tsconfig.json"):
        if (HERMES / "ui" / name).is_file():
            shutil.copy2(HERMES / "ui" / name, ui / name)
    shutil.copytree(SHELF / "shelf-core" / "ui", dst / "shelf-core" / "ui")
    (dst / "hermes" / "desktop").mkdir(parents=True)
    shutil.copy2(
        HERMES / "desktop" / ".inputs-sha256", dst / "hermes" / "desktop" / ".inputs-sha256"
    )
    return ui


def test_the_committed_hermes_page_hash_is_current() -> None:
    assert (
        _check(HERMES / "ui") == 0
    ), "rebuild the page: cd apps/cao-shelf/hermes/ui && npm run build"


def test_an_edited_shared_source_makes_the_hermes_page_stale(tmp_path: Path) -> None:
    ui = _copy_inputs(tmp_path)
    assert _check(ui) == 0
    shared = tmp_path / "shelf-core" / "ui" / "logic" / "answers.ts"
    shared.write_text(shared.read_text(encoding="utf-8") + "\n// edited\n", encoding="utf-8")
    assert _check(ui) == 1


def test_an_edited_page_source_makes_the_hermes_page_stale(tmp_path: Path) -> None:
    ui = _copy_inputs(tmp_path)
    app = ui / "src" / "App.tsx"
    app.write_text(app.read_text(encoding="utf-8") + "\n// edited\n", encoding="utf-8")
    assert _check(ui) == 1
