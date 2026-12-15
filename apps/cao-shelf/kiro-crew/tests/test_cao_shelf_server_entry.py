"""Kiro Crew's entry point, backend/server.py, as Kiro Crew starts it (``python -I``)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import cao_shelf_support as sup
from cao_shelf_support import SECRET

SERVER = Path(__file__).resolve().parents[1] / "backend" / "server.py"


def test_server_py_starts_answers_health_and_refuses_unsigned_calls(tmp_path: Path) -> None:
    port = sup.find_port()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PORT": str(port),
        "KIROCREW_PROXY_SECRET": SECRET,
        "CAO_SHELF_DATA_DIR": str(tmp_path / "data"),
    }
    proc = subprocess.Popen(
        [sys.executable, "-I", str(SERVER)],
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


def test_server_py_needs_a_port() -> None:
    env = {"PATH": os.environ.get("PATH", "")}
    done = subprocess.run(
        [sys.executable, "-I", str(SERVER)],
        env=env,
        capture_output=True,
        timeout=20,
    )
    assert done.returncode == 2 and b"PORT" in done.stderr
