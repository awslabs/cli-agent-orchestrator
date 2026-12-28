"""Kiro Crew's entry point, backend/server.py, as Kiro Crew starts it (``python -I``)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import cao_shelf_support as sup
from cao_shelf_support import SECRET

SERVER = Path(__file__).resolve().parents[1] / "backend" / "server.py"
SHARED = Path(__file__).resolve().parents[2] / "shelf-core" / "cao_shelf"


def _serve_and_check(server: Path, data: Path) -> None:
    """Start ``server`` with ``python -I``; /health answers and an unsigned call gets 401."""
    port = sup.find_port()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PORT": str(port),
        "KIROCREW_PROXY_SECRET": SECRET,
        "CAO_SHELF_DATA_DIR": str(data),
    }
    proc = subprocess.Popen(
        [sys.executable, "-I", str(server)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                    assert json.loads(r.read()) == {"status": "ok"}
                    break
            except OSError:
                assert time.monotonic() < deadline and proc.poll() is None, "server did not start"
                time.sleep(0.05)
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/shelf", timeout=2)
            raise AssertionError("unsigned call was accepted")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
    assert proc.returncode == 0  # SIGTERM shuts down cleanly


def test_server_py_starts_answers_health_and_refuses_unsigned_calls(tmp_path: Path) -> None:
    _serve_and_check(SERVER, tmp_path / "data")


def test_server_py_starts_in_the_installed_app_layout(tmp_path: Path) -> None:
    """Installed, the App is <apps>/cao-shelf with cao_shelf staged in backend/ (install.sh does
    this): outside the repository, server.py must find the package beside itself."""
    backend = tmp_path / "apps-root" / "cao-shelf" / "backend"
    backend.mkdir(parents=True)
    shutil.copy2(SERVER, backend / "server.py")
    shutil.copytree(SHARED, backend / "cao_shelf", ignore=shutil.ignore_patterns("__pycache__"))
    _serve_and_check(backend / "server.py", tmp_path / "data")


def test_server_py_needs_a_port() -> None:
    env = {"PATH": os.environ.get("PATH", "")}
    done = subprocess.run(
        [sys.executable, "-I", str(SERVER)],
        env=env,
        capture_output=True,
        timeout=20,
    )
    assert done.returncode == 2 and b"PORT" in done.stderr


def test_server_py_without_the_shared_package_says_how_to_install(tmp_path: Path) -> None:
    """A copy of the App folder without cao_shelf (kirocrew app install on it) names the fix."""
    alone = tmp_path / "app" / "backend"
    alone.mkdir(parents=True)
    (alone / "server.py").write_text(SERVER.read_text(encoding="utf-8"), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-I", str(alone / "server.py")],
        env={"PATH": os.environ.get("PATH", "")},
        capture_output=True,
        timeout=20,
    )
    assert done.returncode == 1
    assert b"shared package cao_shelf was not found" in done.stderr and b"install.sh" in done.stderr


def test_an_installed_app_never_loads_a_sibling_apps_shelf_core(tmp_path: Path) -> None:
    """Installed at <apps>/cao-shelf/backend, ../shelf-core is another App: it must not run here."""
    apps = tmp_path / "apps-root"
    backend = apps / "cao-shelf" / "backend"
    backend.mkdir(parents=True)
    (backend / "server.py").write_text(SERVER.read_text(encoding="utf-8"), encoding="utf-8")
    marker = tmp_path / "ran"
    hostile = apps / "shelf-core" / "cao_shelf"
    hostile.mkdir(parents=True)
    (hostile / "__init__.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    (hostile / "http.py").write_text("def main(root):\n    return 0\n", encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-I", str(backend / "server.py")],
        env={"PATH": os.environ.get("PATH", "")},
        capture_output=True,
        timeout=20,
    )
    assert done.returncode == 1
    assert b"not found in backend/;" in done.stderr
    assert not marker.exists()
