"""The plugin loads cao_shelf only from the repository layout apps/cao-shelf/{hermes,shelf-core}."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PLUGIN_API = Path(__file__).resolve().parents[1] / "dashboard" / "plugin_api.py"


def test_a_copied_plugin_does_not_load_a_nearby_shelf_core(tmp_path: Path) -> None:
    root = tmp_path / "plugins"
    dashboard = root / "cao-shelf" / "dashboard"
    dashboard.mkdir(parents=True)
    (dashboard / "plugin_api.py").write_text(PLUGIN_API.read_text(encoding="utf-8"))
    marker = tmp_path / "ran"
    hostile = root / "shelf-core" / "cao_shelf"
    hostile.mkdir(parents=True)
    (hostile / "__init__.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
    code = f"import runpy; runpy.run_path({str(dashboard / 'plugin_api.py')!r})"
    done = subprocess.run(
        [sys.executable, "-c", code],
        env={"PATH": os.environ.get("PATH", "")},
        capture_output=True,
        timeout=30,
    )
    assert done.returncode != 0
    assert b"link the plugin to apps/cao-shelf/hermes" in done.stderr
    assert not marker.exists()
