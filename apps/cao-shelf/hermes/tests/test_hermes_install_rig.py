"""install.sh against a real Hermes Agent, isolated the way the Hermes desktop rig isolates a run.

``HERMES_HOME`` alone does not isolate a Hermes process: profiles and the gateway lock are found
from the platform home too (PROPOSAL.md §6.4.1). So every Hermes command here runs with the six
folder variables of ``scripts/desktop_rig/seed.py`` (``isolated_env``) pointing into a temporary
root, plus PATH and LANG, and with ``env -i``, so nothing of the developer's own environment reaches it.

Needs a Hermes Agent checkout with its environment: set ``HERMES_AGENT_DIR`` to the checkout whose
``.venv/bin/hermes`` runs (``uv sync --frozen`` in it). Without it the test is skipped, or fails when
``CAO_SHELF_NO_SKIPS=1``.

    HERMES_AGENT_DIR=~/src/hermes-agent uv run pytest -m e2e apps/cao-shelf/hermes/tests/test_hermes_install_rig.py
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Iterator

import pytest

# Linux only: the teardown finds this run's Hermes processes by their environment in /proc, which
# macOS does not have; without it a detached Hermes child would outlive the test
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        not Path("/proc/self/environ").is_file(),
        reason="Linux only: the teardown finds the run's processes in /proc/<pid>/environ",
    ),
]

HERMES_DIR = Path(__file__).resolve().parents[1]
INSTALL = HERMES_DIR / "install.sh"
TOKEN = "cao-shelf-rig-token"


def _agent_dir() -> Path:
    raw = os.environ.get("HERMES_AGENT_DIR", "")
    # absolute: the commands run from the temporary root, where a relative path means another folder
    agent = Path(raw).expanduser().resolve() if raw else None
    if agent is None or not (agent / ".venv" / "bin" / "hermes").is_file():
        reason = "HERMES_AGENT_DIR is not set to a Hermes Agent checkout with .venv/bin/hermes"
        if os.environ.get("CAO_SHELF_NO_SKIPS") == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    return agent


class Isolated:
    """A temporary root with the desktop rig's per-process folders, and the env that points at them."""

    def __init__(self, root: Path, agent: Path) -> None:
        self.root = root
        self.agent = agent
        self.home = root / "home"
        self.hermes_home = self.home / ".hermes"
        dirs = {
            "xdg": root / "xdg",
            "state": root / "state",
            "run": root / "run",
            "locks": root / "locks",
        }
        for d in (self.hermes_home, *dirs.values()):
            d.mkdir(parents=True, exist_ok=True)
        dirs["run"].chmod(0o700)
        self.env = {
            "HOME": str(self.home),
            "HERMES_HOME": str(self.hermes_home),
            "XDG_CONFIG_HOME": str(dirs["xdg"]),
            "XDG_STATE_HOME": str(dirs["state"]),
            "XDG_RUNTIME_DIR": str(dirs["run"]),
            "HERMES_GATEWAY_LOCK_DIR": str(dirs["locks"]),
            "LANG": "C.UTF-8",
            "PATH": f"{agent / '.venv' / 'bin'}:/usr/bin:/bin",
            "DESKTOP_RIG_RUN": f"cao-shelf-{os.getpid()}-{uuid.uuid4().hex[:12]}",
        }

    def run(self, *argv: str, timeout: float = 300) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["env", "-i", *(f"{k}={v}" for k, v in self.env.items()), *argv],
            cwd=self.root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def python(self, code: str) -> subprocess.CompletedProcess[str]:
        """Hermes's own Python, with its checkout importable: the real loader code, not a copy."""
        return self.run(
            str(self.agent / ".venv" / "bin" / "python"),
            "-I",
            "-c",
            f"import sys; sys.path.insert(0, {str(self.agent)!r})\n{code}",
        )

    def enabled(self) -> list[str]:
        out = self.python(
            "from hermes_cli.config import load_config\n"
            "import json; print(json.dumps((load_config().get('plugins') or {}).get('enabled') or []))"
        )
        assert out.returncode == 0, out.stderr
        return list(json.loads(out.stdout.strip().splitlines()[-1]))


def _live_snapshot(real: Path | None = None) -> list[str]:
    """What the safety invariant compares: the developer's real Hermes home, before and after.

    Entry names with link targets, and the hash of the root's and each profile's config.yaml and
    of active_profile, so a repointed link or an edited config shows as a change."""
    real = Path.home() / ".hermes" if real is None else real
    if not real.exists():
        return []

    def digest(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "-"

    names = [f"active_profile:{digest(real / 'active_profile')}"]
    for sub in ("profiles", "plugins", "desktop-plugins"):
        folder = real / sub
        for p in sorted(folder.iterdir()) if folder.is_dir() else []:
            target = f"@{os.readlink(p)}" if p.is_symlink() else ""
            names.append(f"{sub}/{p.name}{target}")
    homes = [real, *(sorted((real / "profiles").iterdir()) if (real / "profiles").is_dir() else [])]
    names += [f"{h.name}/config.yaml:{digest(h / 'config.yaml')}" for h in homes]
    return names


def test_the_live_snapshot_sees_a_repointed_link_and_an_edited_config(tmp_path: Path) -> None:
    real = tmp_path / ".hermes"
    (real / "plugins").mkdir(parents=True)
    (real / "profiles" / "work").mkdir(parents=True)
    (real / "profiles" / "work" / "config.yaml").write_text("a: 1\n", encoding="utf-8")
    (real / "plugins" / "x").symlink_to(tmp_path / "one")
    before = _live_snapshot(real)
    (real / "plugins" / "x").unlink()
    (real / "plugins" / "x").symlink_to(tmp_path / "two")
    assert _live_snapshot(real) != before
    before = _live_snapshot(real)
    (real / "profiles" / "work" / "config.yaml").write_text("a: 2\n", encoding="utf-8")
    assert _live_snapshot(real) != before


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


def _tagged_pids(tag: str) -> list[int]:
    """Live pids whose environment carries ``DESKTOP_RIG_RUN=<tag>`` (Linux ``/proc``), as the desktop
    rig's ``procs.tagged_pids`` finds them: never by argv, so no process of the developer's is matched.
    """
    needle = f"DESKTOP_RIG_RUN={tag}".encode() + b"\0"
    found = []
    for entry in Path("/proc").iterdir() if Path("/proc").is_dir() else []:
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            environ = (entry / "environ").read_bytes()
        except OSError:
            continue
        if needle in environ and _alive(int(entry.name)):
            found.append(int(entry.name))
    return found


def _stop_tagged(tag: str, grace: float = 10.0) -> None:
    """Stop every process of this run: the dashboard, and the detached default-plugins child that
    `hermes profile create` leaves running (it would keep writing into the temporary home)."""
    pids = _tagged_pids(tag)
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + wait
        while pids and time.monotonic() < deadline:
            time.sleep(0.1)
            pids = [pid for pid in pids if _alive(pid)]
        if not pids:
            return


def test_teardown_stops_the_tagged_processes_and_no_other() -> None:
    tag = f"cao-shelf-teardown-{uuid.uuid4().hex[:12]}"
    env = {"PATH": "/usr/bin:/bin"}
    tagged = subprocess.Popen(
        ["sleep", "300"], env={**env, "DESKTOP_RIG_RUN": tag}, start_new_session=True
    )
    other = subprocess.Popen(["sleep", "300"], env=env, start_new_session=True)
    try:
        _stop_tagged(tag)
        assert tagged.wait(timeout=10) is not None
        assert other.poll() is None, "a process without the tag was stopped"
    finally:
        for proc in (tagged, other):
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)


@pytest.fixture
def iso(tmp_path: Path) -> Iterator[Isolated]:
    agent = _agent_dir()
    before = _live_snapshot()
    rig = Isolated(tmp_path, agent)
    try:
        yield rig
    finally:
        _stop_tagged(rig.env["DESKTOP_RIG_RUN"])
    assert _live_snapshot() == before, "the real ~/.hermes changed during the rig run"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _get(port: int, path: str) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", headers={"X-Hermes-Session-Token": TOKEN}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def test_install_serve_and_uninstall_against_real_hermes(iso: Isolated) -> None:
    out = iso.run("hermes", "--version")
    assert out.returncode == 0, out.stderr

    # a saved active profile: Hermes follows it even with HERMES_HOME on the root, so the installer
    # must enable in the root profile, where its links are
    out = iso.run("hermes", "profile", "create", "work")
    assert out.returncode == 0, out.stdout + out.stderr
    out = iso.run("hermes", "profile", "use", "work")
    assert out.returncode == 0, out.stdout + out.stderr
    work_config = iso.hermes_home / "profiles" / "work" / "config.yaml"
    active = iso.hermes_home / "active_profile"
    active_before = active.read_bytes()

    # an older per-file install, as the README described before the installer
    old = iso.hermes_home / "desktop-plugins" / "cao-shelf"
    old.mkdir(parents=True)
    (old / "plugin.js").symlink_to(HERMES_DIR / "desktop" / "plugin.js")

    out = iso.run("bash", str(INSTALL), "--cao-url", "http://127.0.0.1:9")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "cao-shelf" in iso.enabled()
    # Not a byte compare of the named profile's config: Hermes's own detached default-plugins child
    # (started by `profile create`) keeps adding platform defaults to it after the command returns.
    work_after = work_config.read_bytes() if work_config.exists() else b""
    assert b"cao-shelf" not in work_after, "the installer enabled the plugin in the named profile"
    assert active.read_bytes() == active_before, "the installer changed the active profile"
    assert (iso.hermes_home / "plugins" / "cao-shelf").resolve() == HERMES_DIR
    assert old.is_symlink() and old.resolve() == HERMES_DIR / "desktop"
    # the old folder is moved beside desktop-plugins, not deleted, and not left where the loader reads
    [backup] = iso.hermes_home.glob("cao-shelf-desktop-backup-*")
    assert (backup / "plugin.js").is_symlink()
    assert sorted(p.name for p in old.parent.iterdir()) == ["cao-shelf"]

    # Hermes's own desktop loader reads the page through the linked folder, byte for byte, and its
    # reconcile pass (which copies unified packages' desktop halves) leaves the link alone.
    out = iso.python(
        "from hermes_cli.desktop_plugin_install import desktop_plugins_root\n"
        "from hermes_cli.desktop_plugin_halves import reconcile_desktop_halves\n"
        "from hermes_constants import get_default_hermes_root\n"
        "from hermes_cli.web_routers import desktop_plugins as dp\n"
        "root = desktop_plugins_root()\n"
        "reconcile_desktop_halves(get_default_hermes_root(), root)\n"
        "out = dp._read(str(root / 'cao-shelf' / 'plugin.js'))\n"
        "import hashlib; print(hashlib.sha256(out['text'].encode()).hexdigest())"
    )
    assert out.returncode == 0, out.stderr
    built = (HERMES_DIR / "desktop" / "plugin.js").read_text(encoding="utf-8")
    assert out.stdout.strip().splitlines()[-1] == hashlib.sha256(built.encode()).hexdigest()
    assert old.is_symlink(), "the reconcile pass replaced the link"

    # The Hermes server mounts the routes: the shelf reads its settings and the history routes answer.
    web = iso.root / "webdist"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html><title>rig</title>", encoding="utf-8")
    port = _free_port()
    iso.env.update({"HERMES_DASHBOARD_SESSION_TOKEN": TOKEN, "HERMES_WEB_DIST": str(web)})
    # a log file, not a pipe: a full pipe would block the server on write
    log_path = iso.root / "dashboard.log"
    log = log_path.open("wb")
    server = subprocess.Popen(
        ["env", "-i", *(f"{k}={v}" for k, v in iso.env.items()), "hermes", "dashboard"]
        + ["--port", str(port), "--host", "127.0.0.1", "--skip-build", "--no-open"],
        cwd=iso.root,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log.close()
    try:
        deadline = time.monotonic() + 120
        while True:
            try:
                code, body = _get(port, "/api/plugins/cao-shelf/status")
                break
            except OSError:
                assert server.poll() is None, log_path.read_text(errors="replace")
                assert time.monotonic() < deadline, "the Hermes dashboard did not start:\n" + (
                    log_path.read_text(errors="replace")
                )
                time.sleep(1)
        assert code == 200 and body["host"] == "hermes"
        code, body = _get(port, "/api/plugins/cao-shelf/config")
        assert code == 200 and body["cao_url"] == "http://127.0.0.1:9"
        code, body = _get(port, "/api/plugins/cao-shelf/history")
        assert code == 200 and body["closed"] == []
        code, body = _get(port, "/api/plugins/cao-shelf/sessions/bad.name/history")
        assert code == 400 and body["error"]["code"] == "invalid_request"
    finally:
        os.killpg(server.pid, signal.SIGTERM)
        try:
            server.wait(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(server.pid, signal.SIGKILL)
            server.wait(timeout=10)

    out = iso.run("bash", str(INSTALL), "--uninstall", "--purge-data")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "cao-shelf" not in iso.enabled()
    assert not (iso.hermes_home / "plugins" / "cao-shelf").exists()
    assert not old.exists() and not old.is_symlink()
    # the purge leaves only owner.lock (empty), the file every runtime of the folder locks
    data = iso.hermes_home / "plugin-data" / "cao-shelf"
    assert sorted(p.name for p in data.iterdir()) == ["owner.lock"]
    assert (data / "owner.lock").stat().st_size == 0
