"""install.sh against a stub ``hermes`` on PATH and a temporary HERMES_HOME. No real Hermes is touched.

The real-Hermes run of the same script is ``test_hermes_install_rig.py`` (marked e2e).
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

HERMES_DIR = Path(__file__).resolve().parents[1]
INSTALL = HERMES_DIR / "install.sh"
# The bash first on the test's PATH, not on the stub PATH below: put Bash 3.2 (macOS's /bin/bash)
# first to run every test under it.
BASH = shutil.which("bash") or "bash"

STUB = r"""#!/usr/bin/env bash
# stub hermes: each call is logged; `plugins enable|disable` fail when STUB_FAIL names them
set -u
echo "$*" >>"$STUB_STATE/calls.log"
if [ "${1:-}" = --profile ]; then
  [ "${2:-}" = default ] || { echo "stub: profile ${2:-} is not the root" >&2; exit 9; }
  shift 2
fi
case "${1:-}" in
  --version)
    if [ "${STUB_FAIL:-}" = version ]; then echo "stub: broken" >&2; exit 1; fi
    echo "Hermes Agent v1.0.3 (stub)" ;;
  plugins)
    if [ "${STUB_FAIL:-}" = "$2" ]; then echo "stub: $2 failed" >&2; exit 1; fi
    case "$2" in
      enable)
        # a slow enable: it waits (bounded) until the test lets it go
        if [ -n "${STUB_BLOCK:-}" ]; then
          touch "$STUB_STATE/blocked"
          for _ in $(seq 600); do [ -e "$STUB_STATE/go" ] && break; sleep 0.1; done
        fi
        touch "$STUB_STATE/enabled" ;;
      disable)
        rm -f "$STUB_STATE/enabled"
        # a Hermes process that starts running the plugin after the installer's first lock check
        if [ -n "${STUB_HOLD:-}" ]; then
          # without fd 9, as Hermes starts its children (subprocess closes inherited fds)
          python3 -I -c "$STUB_HOLDER" "$STUB_HOLD" >"$STUB_STATE/holder.out" 2>&1 </dev/null 9<&- &
          echo $! >"$STUB_STATE/holder.pid"
          for _ in $(seq 100); do grep -q ready "$STUB_STATE/holder.out" 2>/dev/null && break; sleep 0.1; done
        fi ;;
      *) echo "stub: unexpected $*" >&2; exit 9 ;;
    esac ;;
  *) echo "stub: unexpected $*" >&2; exit 9 ;;
esac
"""


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.home = tmp / "home"
        self.hermes_home = self.home / ".hermes"
        self.bin = tmp / "bin"
        self.state = tmp / "state"
        for d in (self.home, self.bin, self.state):
            d.mkdir(parents=True)
        stub = self.bin / "hermes"
        stub.write_text(STUB, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "STUB_STATE": str(self.state),
            "LANG": "C.UTF-8",
        }

    @property
    def plugin_link(self) -> Path:
        return self.hermes_home / "plugins" / "cao-shelf"

    @property
    def desktop(self) -> Path:
        return self.hermes_home / "desktop-plugins" / "cao-shelf"

    @property
    def data(self) -> Path:
        return self.hermes_home / "plugin-data" / "cao-shelf"

    def run(
        self, *args: str, cwd: Path | None = None, install: Path = INSTALL, **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, str(install), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=120,
            cwd=cwd,
        )

    def backups(self) -> list[Path]:
        return sorted(self.hermes_home.glob("cao-shelf-desktop-backup-*"))

    def calls(self) -> list[str]:
        log = self.state / "calls.log"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def snapshot(self) -> list[str]:
        if not self.home.exists():
            return []
        return sorted(
            f"{p.relative_to(self.home)}{'@' + os.readlink(p) if p.is_symlink() else ''}"
            for p in self.home.rglob("*")
        )


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def _assert_purged(rig: Rig) -> None:
    """--purge-data leaves the data folder with only an empty owner.lock."""
    assert sorted(p.name for p in rig.data.iterdir()) == ["owner.lock"]
    assert (rig.data / "owner.lock").stat().st_size == 0, "the last owner's record is cleared"


def _plugin_folder(path: Path) -> Path:
    """The CAO Shelf plugin folder of another checkout that still exists: routes and a page."""
    (path / "dashboard").mkdir(parents=True)
    (path / "dashboard" / "plugin_api.py").write_text("# routes\n", encoding="utf-8")
    (path / "desktop").mkdir()
    (path / "desktop" / "plugin.js").write_text("// page\n", encoding="utf-8")
    return path


def test_the_bash_under_test_is_3_2_or_later(rig: Rig) -> None:
    out = subprocess.run(
        [BASH, "-c", 'echo "${BASH_VERSINFO[0]} ${BASH_VERSINFO[1]} $BASH_VERSION"'],
        env=rig.env,
        capture_output=True,
        text=True,
        check=True,
    )
    major, minor, version = out.stdout.split()
    print(f"install.sh runs under {BASH}: bash {version}")
    assert (int(major), int(minor)) >= (3, 2)


def test_install_links_the_plugin_and_the_desktop_folder_and_enables_it(rig: Rig) -> None:
    out = rig.run()
    assert out.returncode == 0, out.stderr
    assert rig.plugin_link.is_symlink()
    assert rig.plugin_link.resolve() == HERMES_DIR
    # the folder is linked, not plugin.js: Hermes refuses a linked entry file
    assert rig.desktop.is_symlink()
    assert rig.desktop.resolve() == HERMES_DIR / "desktop"
    assert (rig.state / "enabled").exists()
    assert "--profile default plugins enable cao-shelf" in rig.calls()
    assert "Reload desktop plugins" in out.stdout
    assert not rig.data.exists(), "no --cao-url: no settings are written"


def test_install_twice_is_the_same_install(rig: Rig) -> None:
    assert rig.run().returncode == 0
    first = rig.snapshot()
    out = rig.run()
    assert out.returncode == 0, out.stderr
    assert rig.snapshot() == first


def test_dry_run_prints_the_commands_and_changes_nothing(rig: Rig) -> None:
    out = rig.run("--dry-run", "--cao-url", "http://127.0.0.1:9890")
    assert out.returncode == 0, out.stderr
    assert not rig.hermes_home.exists()
    assert "+ ln -sfn" in out.stdout
    assert "+ hermes --profile default plugins enable cao-shelf" in out.stdout
    assert rig.calls() == ["--version"], "only the version check runs"


def test_cao_url_is_checked_and_saved_in_the_plugin_settings(rig: Rig) -> None:
    out = rig.run("--cao-url", "http://localhost:9890/")
    assert out.returncode == 0, out.stderr
    config = json.loads((rig.data / "config.json").read_text(encoding="utf-8"))
    assert config["cao_url"] == "http://localhost:9890"
    assert stat.S_IMODE(rig.data.stat().st_mode) == 0o700
    assert "restart it" in out.stdout, "a running Hermes keeps the old settings in memory"


def test_cao_url_with_an_equals_sign_is_saved(rig: Rig) -> None:
    out = rig.run("--cao-url=http://127.0.0.1:9892")
    assert out.returncode == 0, out.stderr
    config = json.loads((rig.data / "config.json").read_text(encoding="utf-8"))
    assert config["cao_url"] == "http://127.0.0.1:9892"


def test_the_environment_address_alone_is_not_saved(rig: Rig) -> None:
    # Hermes reads CAO_SHELF_CAO_URL itself; only --cao-url saves an address
    out = rig.run(CAO_SHELF_CAO_URL="http://127.0.0.1:9891")
    assert out.returncode == 0, out.stderr
    assert not rig.data.exists()
    assert "cao_url" not in out.stdout


def test_the_environment_address_does_not_refuse_an_install_while_hermes_runs(rig: Rig) -> None:
    rig.data.mkdir(parents=True)
    holder = _hold(rig.data / "owner.lock")
    try:
        out = rig.run(CAO_SHELF_CAO_URL="http://127.0.0.1:9891")
    finally:
        holder.kill()
        holder.wait()
    assert out.returncode == 0, out.stderr
    assert "refused" not in out.stderr
    assert sorted(p.name for p in rig.data.iterdir()) == ["owner.lock"]


@pytest.mark.parametrize(
    "url", ["http://example.com:9889", "https://127.0.0.1:9889", "http://127.0.0.1:9889/api"]
)
def test_a_cao_url_that_is_not_loopback_http_is_refused_before_any_change(
    rig: Rig, url: str
) -> None:
    out = rig.run("--cao-url", url)
    assert out.returncode == 2
    assert "CAO address is refused" in out.stderr
    assert not rig.hermes_home.exists()
    assert not any("plugins enable" in c for c in rig.calls())


def test_an_older_per_file_install_is_replaced_by_the_folder_link(rig: Rig) -> None:
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to(HERMES_DIR / "desktop" / "plugin.js")
    out = rig.run()
    assert out.returncode == 0, out.stderr
    assert rig.desktop.is_symlink()
    assert rig.desktop.resolve() == HERMES_DIR / "desktop"


def test_a_hermes_copy_of_this_package_is_replaced_by_the_folder_link(rig: Rig) -> None:
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").write_text("// old copy\n", encoding="utf-8")
    (rig.desktop / ".hermes-package.json").write_text(
        json.dumps({"package": "cao-shelf", "source": "/x"}), encoding="utf-8"
    )
    # Hermes copies the whole desktop/ folder, build stamp included
    (rig.desktop / ".inputs-sha256").write_text("abc\n", encoding="utf-8")
    out = rig.run()
    assert out.returncode == 0, out.stderr
    assert rig.desktop.is_symlink()


@pytest.mark.parametrize(
    "files",
    [
        {"plugin.js": "// a user's own page\n"},
        {"plugin.js": "x", ".hermes-package.json": json.dumps({"package": "other"})},
        {"plugin.js": "x", ".hermes-package.json": "not json"},
        {"notes.txt": "mine"},
        {"plugin.js": "x", ".notes": "mine"},
        {".inputs-sha256": "abc", "plugin.js": "x"},
        {"plugin.js": "@link", ".inputs-sha256/notes.txt": "mine"},
        {"plugin.js": "@link", ".hermes-package.json/notes.txt": "mine"},
        {"plugin.js": "@other"},
        {"plugin.js": "@link", ".hermes-package.json": json.dumps({"package": "other"})},
    ],
)
def test_a_desktop_folder_with_files_that_are_not_ours_is_left_alone(
    rig: Rig, files: dict[str, str]
) -> None:
    rig.desktop.mkdir(parents=True)
    for name, text in files.items():
        path = rig.desktop / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if text == "@link":  # an older per-file link, which alone would be replaceable
            path.symlink_to(HERMES_DIR / "desktop" / "plugin.js")
        elif text == "@other":  # a link to another plugin's page
            path.symlink_to("/opt/other-plugin/desktop/plugin.js")
        else:
            path.write_text(text, encoding="utf-8")
    before = rig.snapshot()
    out = rig.run()
    assert out.returncode == 2
    assert "holds other files" in out.stderr
    assert rig.snapshot() == before
    assert not any("plugins enable" in c for c in rig.calls())


def test_a_double_dot_file_beside_an_old_link_keeps_the_folder(rig: Rig) -> None:
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to(HERMES_DIR / "desktop" / "plugin.js")
    (rig.desktop / "..notes").write_text("mine", encoding="utf-8")
    out = rig.run()
    assert out.returncode == 2
    assert "holds other files" in out.stderr
    assert (rig.desktop / "..notes").exists()


def test_an_older_link_into_a_moved_checkout_is_replaced(rig: Rig) -> None:
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to("/old/checkout/apps/cao-shelf/hermes/desktop/plugin.js")
    out = rig.run()
    assert out.returncode == 0, out.stderr
    assert rig.desktop.is_symlink()


def test_an_empty_desktop_folder_is_replaced_by_the_folder_link(rig: Rig) -> None:
    rig.desktop.mkdir(parents=True)
    out = rig.run()
    assert out.returncode == 0, out.stderr
    assert rig.desktop.is_symlink()


def test_a_regular_file_at_the_desktop_path_is_left_alone(rig: Rig) -> None:
    rig.desktop.parent.mkdir(parents=True)
    rig.desktop.write_text("mine", encoding="utf-8")
    out = rig.run()
    assert out.returncode == 2
    assert "is not a folder or a link" in out.stderr
    assert rig.desktop.read_text(encoding="utf-8") == "mine"
    assert not rig.plugin_link.exists()


def test_a_plugin_path_that_is_not_a_link_is_left_alone(rig: Rig) -> None:
    rig.plugin_link.mkdir(parents=True)
    (rig.plugin_link / "mine.txt").write_text("mine", encoding="utf-8")
    out = rig.run()
    assert out.returncode == 2
    assert "is not a link" in out.stderr
    assert (rig.plugin_link / "mine.txt").exists()


def test_hermes_missing_is_a_usage_error(rig: Rig) -> None:
    (rig.bin / "hermes").unlink()
    out = rig.run()
    assert out.returncode == 2
    assert "hermes is not on PATH" in out.stderr
    assert not rig.hermes_home.exists()


def test_a_failed_hermes_version_is_a_usage_error(rig: Rig) -> None:
    out = rig.run(STUB_FAIL="version")
    assert out.returncode == 2
    assert "hermes --version failed" in out.stderr
    assert not rig.hermes_home.exists()


@pytest.mark.parametrize("missing", ["shelf-core", "page", "import"])
def test_a_checkout_without_shelf_core_or_the_built_page_is_a_usage_error(
    rig: Rig, tmp_path: Path, missing: str
) -> None:
    # a copy of the installer in a checkout that lacks one part
    shelf = tmp_path / "checkout" / "apps" / "cao-shelf"
    (shelf / "hermes").mkdir(parents=True)
    (shelf / "hermes" / "install.sh").write_bytes(INSTALL.read_bytes())
    if missing == "page":
        (shelf / "shelf-core").symlink_to(HERMES_DIR.parent / "shelf-core")
    if missing == "import":  # a shelf-core that python3 cannot import
        (shelf / "shelf-core" / "cao_shelf").mkdir(parents=True)
        (shelf / "shelf-core" / "cao_shelf" / "__init__.py").write_text("", encoding="utf-8")
        (shelf / "hermes" / "desktop").mkdir()
        (shelf / "hermes" / "desktop" / "plugin.js").write_text("//\n", encoding="utf-8")
    out = subprocess.run(
        [BASH, str(shelf / "hermes" / "install.sh"), "--cao-url", "http://127.0.0.1:9890"],
        env=rig.env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 2
    message = {
        "shelf-core": "shelf-core not found",
        "page": "page is not built",
        "import": "python3 cannot import shelf-core",
    }[missing]
    assert message in out.stderr
    assert rig.calls() == ([] if missing != "import" else ["--version"])
    assert not rig.hermes_home.exists()


def test_a_failed_disable_is_exit_5_and_keeps_the_links(rig: Rig) -> None:
    assert rig.run().returncode == 0
    out = rig.run("--uninstall", STUB_FAIL="disable")
    assert out.returncode == 5
    assert "hermes plugins disable cao-shelf failed" in out.stderr
    assert rig.plugin_link.is_symlink() and rig.desktop.is_symlink()


def test_a_failed_enable_is_exit_5(rig: Rig) -> None:
    out = rig.run(STUB_FAIL="enable")
    assert out.returncode == 5
    assert "hermes plugins enable cao-shelf failed" in out.stderr
    assert "The plugin link is in place" in out.stderr
    assert not rig.desktop.exists() and not rig.desktop.is_symlink(), "the page waits for enable"


def test_accept_relay_risk_is_refused_in_this_version(rig: Rig) -> None:
    out = rig.run("--accept-relay-risk")
    assert out.returncode == 2
    assert "remote control is not in this version" in out.stderr
    assert rig.calls() == []


@pytest.mark.parametrize("suffix", ["", "/.", "/", "/sub/.."])
def test_a_profile_home_is_refused(rig: Rig, tmp_path: Path, suffix: str) -> None:
    for root in (rig.hermes_home, tmp_path / "custom"):
        out = rig.run(HERMES_HOME=f"{root / 'profiles' / 'work'}{suffix}")
        assert out.returncode == 2
        assert "is a profile" in out.stderr
    assert rig.calls() == []


@pytest.mark.parametrize(
    "spelling", ["~/custom-hermes", "$HOME/custom-hermes", " ~/custom-hermes "]
)
def test_hermes_home_is_expanded_as_hermes_expands_it(rig: Rig, spelling: str) -> None:
    out = rig.run(HERMES_HOME=spelling)
    assert out.returncode == 0, out.stderr
    assert (rig.home / "custom-hermes" / "plugins" / "cao-shelf").is_symlink()


def test_a_hermes_home_inside_the_default_home_is_refused(rig: Rig) -> None:
    out = rig.run(HERMES_HOME=str(rig.hermes_home / "sandbox"))
    assert out.returncode == 2
    assert "inside the default home" in out.stderr
    assert rig.calls() == []
    assert rig.run(HERMES_HOME=str(rig.hermes_home)).returncode == 0, "the default home itself"


# root ignores the folder modes these tests set, as in test/agent_plugins/test_validation.py
needs_file_modes = pytest.mark.skipif(
    os.geteuid() == 0, reason="root bypasses directory mode restrictions"
)


@needs_file_modes
def test_a_failed_file_step_is_exit_1(rig: Rig) -> None:
    (rig.hermes_home / "plugins").mkdir(parents=True)
    (rig.hermes_home / "plugins").chmod(0o500)
    try:
        out = rig.run()
    finally:
        (rig.hermes_home / "plugins").chmod(0o700)
    assert out.returncode == 1
    assert not any("plugins enable" in c for c in rig.calls())


def test_the_data_dir_suffix_names_the_default_home(rig: Rig) -> None:
    out = rig.run(HERMES_DATA_DIR_SUFFIX="-dev")
    assert out.returncode == 0, out.stderr
    assert (rig.home / ".hermes-dev" / "plugins" / "cao-shelf").is_symlink()
    assert not rig.hermes_home.exists()
    # a folder inside the suffixed default home is refused, as for ~/.hermes
    out = rig.run(HERMES_DATA_DIR_SUFFIX="-dev", HERMES_HOME=str(rig.home / ".hermes-dev" / "x"))
    assert out.returncode == 2 and "inside the default home" in out.stderr


def test_dot_dot_after_a_link_is_applied_as_the_os_applies_it(rig: Rig) -> None:
    (rig.home / "stores" / "current").mkdir(parents=True)
    (rig.home / "alias").symlink_to(rig.home / "stores" / "current")
    out = rig.run(HERMES_HOME=str(rig.home / "alias" / ".." / "hermes-home"))
    assert out.returncode == 0, out.stderr
    assert (rig.home / "stores" / "hermes-home" / "plugins" / "cao-shelf").is_symlink()
    assert not (rig.home / "hermes-home").exists()


def test_a_profile_reached_through_a_link_is_refused(rig: Rig) -> None:
    (rig.hermes_home / "profiles" / "work").mkdir(parents=True)
    (rig.home / "work-link").symlink_to(rig.hermes_home / "profiles" / "work")
    out = rig.run(HERMES_HOME=str(rig.home / "work-link"))
    assert out.returncode == 2 and "is a profile" in out.stderr


def test_uninstall_without_hermes_removes_the_links_and_the_data(rig: Rig) -> None:
    assert rig.run("--cao-url", "http://127.0.0.1:9890").returncode == 0
    (rig.bin / "hermes").unlink()
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 0, out.stderr
    assert "not disabled" in out.stderr
    assert not rig.plugin_link.is_symlink() and not rig.desktop.is_symlink()
    _assert_purged(rig)


def test_a_home_below_a_folder_named_profiles_is_not_a_profile(rig: Rig, tmp_path: Path) -> None:
    home = tmp_path / "srv" / "profiles" / "alice"
    home.mkdir(parents=True)
    out = rig.run(HOME=str(home))
    assert out.returncode == 0, out.stderr
    assert (home / ".hermes" / "plugins" / "cao-shelf").is_symlink()


@pytest.mark.parametrize(
    "args", [["--purge-data"], ["--bogus"], ["--cao-url"], ["--uninstall", "--replace"]]
)
def test_bad_options_are_usage_errors(rig: Rig, args: list[str]) -> None:
    out = rig.run(*args)
    assert out.returncode == 2
    assert rig.calls() == []


def test_help_prints_the_usage(rig: Rig) -> None:
    out = rig.run("--help")
    assert out.returncode == 0
    assert "./install.sh --uninstall [--purge-data] [--dry-run]" in out.stdout


def test_hermes_home_is_honoured(rig: Rig, tmp_path: Path) -> None:
    other = tmp_path / "other-hermes"
    out = rig.run(HERMES_HOME=str(other))
    assert out.returncode == 0, out.stderr
    assert (other / "plugins" / "cao-shelf").is_symlink()
    assert not rig.hermes_home.exists()


def test_uninstall_disables_and_removes_the_links_and_keeps_the_settings(rig: Rig) -> None:
    assert rig.run("--cao-url", "http://127.0.0.1:9890").returncode == 0
    out = rig.run("--uninstall")
    assert out.returncode == 0, out.stderr
    assert "--profile default plugins disable cao-shelf" in rig.calls()
    assert not (rig.state / "enabled").exists()
    assert not rig.plugin_link.exists() and not rig.plugin_link.is_symlink()
    assert not rig.desktop.exists() and not rig.desktop.is_symlink()
    assert (rig.data / "config.json").exists()
    assert "--purge-data" in out.stdout


def test_uninstall_with_purge_data_removes_the_settings(rig: Rig) -> None:
    assert rig.run("--cao-url", "http://127.0.0.1:9890").returncode == 0
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 0, out.stderr
    _assert_purged(rig)


def test_uninstall_leaves_a_link_to_another_checkout(rig: Rig, tmp_path: Path) -> None:
    other = _plugin_folder(tmp_path / "other-checkout")
    rig.plugin_link.parent.mkdir(parents=True)
    rig.plugin_link.symlink_to(other)
    out = rig.run("--uninstall")
    assert out.returncode == 0, out.stderr
    assert rig.plugin_link.is_symlink()
    assert "not a link to" in out.stderr
    assert rig.calls() == [], "another checkout's install stays enabled"


def test_purge_data_is_refused_for_another_checkouts_install(rig: Rig, tmp_path: Path) -> None:
    other = _plugin_folder(tmp_path / "other-checkout")
    rig.plugin_link.parent.mkdir(parents=True)
    rig.plugin_link.symlink_to(other)
    rig.data.mkdir(parents=True)
    (rig.data / "config.json").write_text("{}", encoding="utf-8")
    (rig.data / "ledger.json").write_text("{}", encoding="utf-8")
    before = rig.snapshot()
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 2
    assert "--purge-data refused" in out.stderr
    assert rig.snapshot() == before
    assert rig.calls() == []


def test_purge_data_after_an_earlier_uninstall_removes_the_orphaned_data(rig: Rig) -> None:
    assert rig.run("--cao-url", "http://127.0.0.1:9890").returncode == 0
    assert rig.run("--uninstall").returncode == 0
    assert rig.data.exists()
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 0, out.stderr
    _assert_purged(rig)


def test_uninstall_removes_the_older_per_file_link_and_keeps_other_files(rig: Rig) -> None:
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to(HERMES_DIR / "desktop" / "plugin.js")
    out = rig.run("--uninstall")
    assert out.returncode == 0, out.stderr
    assert not rig.desktop.exists()
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to(HERMES_DIR / "desktop" / "plugin.js")
    (rig.desktop / "mine.txt").write_text("mine", encoding="utf-8")
    out = rig.run("--uninstall")
    assert out.returncode == 0, out.stderr
    assert not (rig.desktop / "plugin.js").is_symlink()
    assert (rig.desktop / "mine.txt").exists()


REMOVED = "CAO Shelf is removed from Hermes"
NOT_FOUND = "No CAO Shelf install from this checkout was found"


def test_uninstall_says_removed_only_when_it_removed_a_link(rig: Rig, tmp_path: Path) -> None:
    assert rig.run().returncode == 0
    out = rig.run("--uninstall")
    assert REMOVED in out.stdout and NOT_FOUND not in out.stdout
    # nothing left to remove
    out = rig.run("--uninstall")
    assert out.returncode == 0, out.stderr
    assert NOT_FOUND in out.stdout and REMOVED not in out.stdout
    assert "Settings and history stay" not in out.stdout, "no data folder: nothing stays"
    # another checkout's link is left, so nothing was removed
    other = _plugin_folder(tmp_path / "other-checkout")
    rig.plugin_link.symlink_to(other)
    out = rig.run("--uninstall")
    assert NOT_FOUND in out.stdout and REMOVED not in out.stdout


def test_uninstall_dry_run_says_nothing_was_changed(rig: Rig) -> None:
    assert rig.run().returncode == 0
    out = rig.run("--uninstall", "--dry-run")
    assert out.returncode == 0, out.stderr
    assert "Dry run: nothing was changed" in out.stdout
    assert REMOVED not in out.stdout


def test_purging_orphaned_data_says_so(rig: Rig) -> None:
    rig.data.mkdir(parents=True)
    (rig.data / "config.json").write_text("{}", encoding="utf-8")
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 0, out.stderr
    assert NOT_FOUND in out.stdout and "Removed settings and history" in out.stdout
    _assert_purged(rig)


def test_uninstall_dry_run_changes_nothing(rig: Rig) -> None:
    assert rig.run().returncode == 0
    before, calls = rig.snapshot(), rig.calls()
    out = rig.run("--uninstall", "--purge-data", "--dry-run")
    assert out.returncode == 0, out.stderr
    assert rig.snapshot() == before
    assert rig.calls() == calls, "a dry run runs no hermes command"
    assert (rig.state / "enabled").exists()
    assert "+ rm " in out.stdout
    assert "+ hermes --profile default plugins disable cao-shelf" in out.stdout


def test_uninstall_when_nothing_is_installed_runs_no_hermes_command(rig: Rig) -> None:
    out = rig.run("--uninstall")
    assert out.returncode == 0, out.stderr
    assert rig.calls() == []


# --- the old desktop folder, links of other checkouts, and the owner lock ---


def _hermes_copy(desktop: Path, page: str = "// a page someone edited\n") -> None:
    """A copy Hermes made of this package, with an edited plugin.js: desktop_is_replaceable accepts it."""
    desktop.mkdir(parents=True)
    (desktop / "plugin.js").write_text(page, encoding="utf-8")
    (desktop / ".hermes-package.json").write_text(
        json.dumps({"package": "cao-shelf", "source": "/x"}), encoding="utf-8"
    )


def _checkout(root: Path) -> Path:
    """A second checkout: its own install.sh and page, the shared backend of this one."""
    shelf = root / "apps" / "cao-shelf"
    _plugin_folder(shelf / "hermes")
    (shelf / "hermes" / "install.sh").write_bytes(INSTALL.read_bytes())
    (shelf / "shelf-core").symlink_to(HERMES_DIR.parent / "shelf-core")
    return (shelf / "hermes").resolve()


def test_an_edited_desktop_copy_is_moved_to_a_backup_not_deleted(rig: Rig) -> None:
    _hermes_copy(rig.desktop)
    out = rig.run()
    assert out.returncode == 0, out.stderr
    assert rig.desktop.is_symlink() and rig.desktop.resolve() == HERMES_DIR / "desktop"
    [backup] = rig.backups()
    assert (backup / "plugin.js").read_text(encoding="utf-8") == "// a page someone edited\n"
    assert str(backup) in out.stdout
    # Hermes loads a page from every folder in desktop-plugins, so the backup is not there
    assert sorted(p.name for p in rig.desktop.parent.iterdir()) == ["cao-shelf"]


def test_a_failed_enable_leaves_the_old_desktop_folder_in_place(rig: Rig) -> None:
    _hermes_copy(rig.desktop)
    out = rig.run(STUB_FAIL="enable")
    assert out.returncode == 5
    assert not rig.desktop.is_symlink()
    assert (rig.desktop / "plugin.js").read_text(encoding="utf-8") == "// a page someone edited\n"
    assert rig.backups() == []
    assert f"{rig.desktop} is not changed" in out.stderr


def test_each_backup_gets_its_own_name(rig: Rig) -> None:
    _hermes_copy(rig.desktop, "// first\n")
    assert rig.run().returncode == 0
    rig.desktop.unlink()
    _hermes_copy(rig.desktop, "// second\n")
    out = rig.run()
    assert out.returncode == 0, out.stderr
    pages = sorted((b / "plugin.js").read_text(encoding="utf-8") for b in rig.backups())
    assert pages == ["// first\n", "// second\n"]


def test_a_dry_run_moves_no_old_folder(rig: Rig) -> None:
    _hermes_copy(rig.desktop)
    before = rig.snapshot()
    out = rig.run("--dry-run")
    assert out.returncode == 0, out.stderr
    assert rig.snapshot() == before
    assert "+ mv " in out.stdout


@pytest.mark.parametrize("which", ["plugin", "desktop"])
def test_install_does_not_take_over_another_checkouts_link(
    rig: Rig, tmp_path: Path, which: str
) -> None:
    other = _plugin_folder(tmp_path / "checkout-a" / "hermes")
    link, target = (
        (rig.plugin_link, other) if which == "plugin" else (rig.desktop, other / "desktop")
    )
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    before = rig.snapshot()
    out = rig.run()
    assert out.returncode == 2
    assert str(link) in out.stderr and str(target) in out.stderr and str(HERMES_DIR) in out.stderr
    assert "--replace" in out.stderr
    assert rig.snapshot() == before
    assert rig.calls() == ["--version"]


def test_replace_takes_over_another_checkouts_links_and_says_so(rig: Rig, tmp_path: Path) -> None:
    other = _plugin_folder(tmp_path / "checkout-a" / "hermes")
    rig.plugin_link.parent.mkdir(parents=True)
    rig.plugin_link.symlink_to(other)
    rig.desktop.parent.mkdir(parents=True)
    rig.desktop.symlink_to(other / "desktop")
    out = rig.run("--replace")
    assert out.returncode == 0, out.stderr
    assert rig.plugin_link.resolve() == HERMES_DIR
    assert rig.desktop.resolve() == HERMES_DIR / "desktop"
    assert f"{rig.plugin_link} linked to {other}" in out.stderr
    assert f"{rig.desktop} linked to {other / 'desktop'}" in out.stderr


def test_a_dangling_link_from_a_moved_checkout_is_replaced(rig: Rig, tmp_path: Path) -> None:
    gone = tmp_path / "moved-away" / "hermes"
    rig.plugin_link.parent.mkdir(parents=True)
    rig.plugin_link.symlink_to(gone)
    rig.desktop.parent.mkdir(parents=True)
    rig.desktop.symlink_to(gone / "desktop")
    out = rig.run()
    assert out.returncode == 0, out.stderr
    assert rig.plugin_link.resolve() == HERMES_DIR
    assert rig.desktop.resolve() == HERMES_DIR / "desktop"
    assert f"{rig.plugin_link} linked to {gone}, which is gone" in out.stderr


def test_two_checkouts_uninstalling_b_leaves_a_working(rig: Rig, tmp_path: Path) -> None:
    a = _checkout(tmp_path / "checkout-a")
    out = rig.run(install=a / "install.sh")
    assert out.returncode == 0, out.stderr
    assert rig.plugin_link.resolve() == a
    out = rig.run()  # checkout B
    assert out.returncode == 2
    out = rig.run("--uninstall")  # checkout B
    assert out.returncode == 0, out.stderr
    assert rig.plugin_link.resolve() == a and rig.desktop.resolve() == a / "desktop"
    assert (rig.state / "enabled").exists(), "A's install stays enabled"


def test_purge_data_is_refused_while_the_desktop_link_belongs_to_another_checkout(
    rig: Rig, tmp_path: Path
) -> None:
    other = _plugin_folder(tmp_path / "checkout-a" / "hermes") / "desktop"
    rig.desktop.parent.mkdir(parents=True)
    rig.desktop.symlink_to(other)
    rig.data.mkdir(parents=True)
    (rig.data / "ledger.json").write_text("{}", encoding="utf-8")
    before = rig.snapshot()
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 2
    assert "--purge-data refused" in out.stderr and str(rig.desktop) in out.stderr
    assert rig.snapshot() == before
    assert rig.calls() == []


def test_install_dry_run_says_it_would_install(rig: Rig) -> None:
    out = rig.run("--dry-run")
    assert out.returncode == 0, out.stderr
    assert "is installed" not in out.stdout
    assert "Dry run: nothing was changed. The commands above would install CAO Shelf" in out.stdout


def test_python_does_not_import_from_the_current_folder(rig: Rig, tmp_path: Path) -> None:
    planted = tmp_path / "planted"
    planted.mkdir()
    for module in ("pathlib", "json", "fcntl", "errno"):
        (planted / f"{module}.py").write_text(
            f"open({str(tmp_path / 'ran')!r}, 'a').write({module!r} + '\\n')\n", encoding="utf-8"
        )
    _hermes_copy(rig.desktop)
    assert rig.run("--dry-run", "--cao-url", "http://127.0.0.1:9890", cwd=planted).returncode == 0
    assert rig.run("--cao-url", "http://127.0.0.1:9890", cwd=planted).returncode == 0
    (rig.data / "owner.lock").write_text("\n", encoding="utf-8")
    out = rig.run("--uninstall", "--purge-data", cwd=planted)
    assert out.returncode == 0, out.stderr
    assert not (tmp_path / "ran").exists(), (tmp_path / "ran").read_text(encoding="utf-8")


@pytest.mark.parametrize("args", [["--cao-url", ""], ["--cao-url="]])
def test_an_empty_cao_url_is_a_usage_error(rig: Rig, args: list[str]) -> None:
    out = rig.run(*args)
    assert out.returncode == 2
    assert "--cao-url needs a value" in out.stderr
    assert rig.calls() == []


def test_uninstall_names_what_it_removed_and_what_it_left(rig: Rig, tmp_path: Path) -> None:
    assert rig.run().returncode == 0
    other = _plugin_folder(tmp_path / "checkout-a" / "hermes")
    rig.plugin_link.unlink()
    rig.plugin_link.symlink_to(other)
    out = rig.run("--uninstall")
    assert out.returncode == 0, out.stderr
    assert REMOVED not in out.stdout
    assert f"Removed {rig.desktop}" in out.stdout
    assert f"Left {rig.plugin_link} (it links to {other})" in out.stdout
    assert "still enabled" in out.stdout
    assert rig.plugin_link.is_symlink() and not rig.desktop.is_symlink()


HOLDER = r"""
import fcntl, json, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
os.write(fd, b"\n" + json.dumps({"pid": os.getpid(), "kind": "hermes gateway", "since": time.time()}).encode() + b"\n")
print("ready", flush=True)
sys.stdin.read()
"""


def test_purge_data_is_refused_while_a_hermes_process_holds_the_owner_lock(rig: Rig) -> None:
    assert rig.run("--cao-url", "http://127.0.0.1:9890").returncode == 0
    holder = subprocess.Popen(
        ["python3", "-I", "-c", HOLDER, str(rig.data / "owner.lock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
        before, calls = rig.snapshot(), rig.calls()
        out = rig.run("--uninstall", "--purge-data")
        assert out.returncode == 2
        assert "--purge-data refused" in out.stderr
        assert f"pid {holder.pid}" in out.stderr
        assert "hermes --profile default gateway stop" in out.stderr, "it says to quit Hermes first"
        assert rig.snapshot() == before and rig.calls() == calls, "nothing was changed"
    finally:
        holder.communicate("", timeout=30)
    # once that process has exited, the lock file it leaves does not block
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 0, out.stderr
    _assert_purged(rig)


def test_install_says_how_the_gateway_loads_the_rpc_methods(rig: Rig) -> None:
    out = rig.run()
    assert out.returncode == 0, out.stderr
    text = " ".join(out.stdout.split())
    restart = "hermes --profile default gateway restart"
    assert f"if no Hermes gateway was running, run `{restart}` once" in text
    assert "`hermes gateway restart`" not in text, "a bare restart follows a saved active_profile"
    assert "restart every Hermes process that loads it" in text


# --- round 2: one rule for links, the lock held through the purge and the settings write ---

HELD = r"""
import fcntl, json, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
os.write(fd, b"\n" + json.dumps({"pid": os.getpid(), "kind": "hermes gateway", "since": time.time()}).encode() + b"\n")
print("ready", flush=True)
time.sleep(60)
"""


def _hold(path: Path) -> subprocess.Popen[str]:
    """A process that holds ``path`` as the plugin's runtime holds owner.lock."""
    holder = subprocess.Popen(
        ["python3", "-I", "-c", HELD, str(path)], stdout=subprocess.PIPE, text=True
    )
    assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
    return holder


def test_a_link_to_a_folder_that_is_not_a_cao_shelf_plugin_is_replaced(
    rig: Rig, tmp_path: Path
) -> None:
    # the old README linked the pre-move path, which now holds only the docs
    old = tmp_path / "checkout" / "examples" / "ui" / "apps" / "cao-shelf" / "hermes"
    old.mkdir(parents=True)
    for name in ("README.md", "PROPOSAL.md"):
        (old / name).write_text("docs\n", encoding="utf-8")
    rig.plugin_link.parent.mkdir(parents=True)
    rig.plugin_link.symlink_to(old)
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to(old / "desktop" / "plugin.js")
    out = rig.run()
    assert out.returncode == 0, out.stderr
    assert rig.plugin_link.resolve() == HERMES_DIR
    assert rig.desktop.resolve() == HERMES_DIR / "desktop"
    assert (
        f"{rig.plugin_link} linked to {old}, which is not a CAO Shelf plugin folder" in out.stderr
    )


def test_uninstall_removes_a_dangling_link_disables_and_purges(rig: Rig, tmp_path: Path) -> None:
    gone = tmp_path / "moved-away" / "hermes"
    rig.plugin_link.parent.mkdir(parents=True)
    rig.plugin_link.symlink_to(gone)
    rig.desktop.parent.mkdir(parents=True)
    rig.desktop.symlink_to(gone / "desktop")
    rig.data.mkdir(parents=True)
    (rig.data / "config.json").write_text("{}", encoding="utf-8")
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 0, out.stderr
    assert not rig.plugin_link.is_symlink() and not rig.desktop.is_symlink()
    assert "--profile default plugins disable cao-shelf" in rig.calls()
    _assert_purged(rig)
    assert "CAO Shelf is removed from Hermes" in out.stdout


def test_uninstall_goes_on_when_disable_fails_for_a_stale_link(rig: Rig, tmp_path: Path) -> None:
    # Hermes cannot find a plugin behind a dangling link, so its disable fails
    rig.plugin_link.parent.mkdir(parents=True)
    rig.plugin_link.symlink_to(tmp_path / "moved-away" / "hermes")
    out = rig.run("--uninstall", STUB_FAIL="disable")
    assert out.returncode == 0, out.stderr
    assert "could not disable" in out.stderr
    assert not rig.plugin_link.is_symlink()


def test_a_legacy_page_link_to_another_live_checkout_needs_replace(
    rig: Rig, tmp_path: Path
) -> None:
    other = _plugin_folder(tmp_path / "checkout-a" / "apps" / "cao-shelf" / "hermes")
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to(other / "desktop" / "plugin.js")
    before = rig.snapshot()
    out = rig.run()
    assert out.returncode == 2
    assert str(rig.desktop / "plugin.js") in out.stderr and str(other) in out.stderr
    assert "--replace" in out.stderr
    assert rig.snapshot() == before
    out = rig.run("--replace")
    assert out.returncode == 0, out.stderr
    assert rig.desktop.resolve() == HERMES_DIR / "desktop"
    [backup] = rig.backups()
    assert (backup / "plugin.js").resolve() == other / "desktop" / "plugin.js"


def test_purge_is_refused_while_a_legacy_page_link_belongs_to_another_checkout(
    rig: Rig, tmp_path: Path
) -> None:
    other = _plugin_folder(tmp_path / "checkout-a" / "apps" / "cao-shelf" / "hermes")
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to(other / "desktop" / "plugin.js")
    rig.data.mkdir(parents=True)
    (rig.data / "ledger.json").write_text("{}", encoding="utf-8")
    before = rig.snapshot()
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 2
    assert "--purge-data refused" in out.stderr and str(rig.desktop / "plugin.js") in out.stderr
    assert rig.snapshot() == before
    assert rig.calls() == []


def test_purge_is_refused_when_the_owner_lock_cannot_be_tested(rig: Rig, tmp_path: Path) -> None:
    assert rig.run().returncode == 0
    rig.data.mkdir(parents=True)
    (rig.data / "ledger.json").write_text("{}", encoding="utf-8")
    (tmp_path / "elsewhere").write_text("\n", encoding="utf-8")
    (rig.data / "owner.lock").symlink_to(tmp_path / "elsewhere")  # the plugin cannot lock it either
    before, calls = rig.snapshot(), rig.calls()
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 2
    assert "cannot tell whether a Hermes process holds" in out.stderr
    assert rig.snapshot() == before and rig.calls() == calls


def test_a_linked_data_folder_is_refused_for_purge(rig: Rig, tmp_path: Path) -> None:
    assert rig.run().returncode == 0
    target = tmp_path / "data-elsewhere"
    target.mkdir()
    (target / "ledger.json").write_text("{}", encoding="utf-8")
    rig.data.parent.mkdir(parents=True)
    rig.data.symlink_to(target)
    before, calls = rig.snapshot(), rig.calls()
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 2
    assert f"{rig.data} is a link to {target}" in out.stderr
    assert rig.snapshot() == before and rig.calls() == calls
    assert (target / "ledger.json").exists()


def test_purge_takes_the_lock_again_after_the_disable(rig: Rig) -> None:
    """A Hermes process that starts running the plugin after the first check keeps its data."""
    assert rig.run("--cao-url", "http://127.0.0.1:9890").returncode == 0
    out = rig.run(
        "--uninstall",
        "--purge-data",
        STUB_HOLD=str(rig.data / "owner.lock"),
        STUB_HOLDER=HELD,
    )
    pid = int((rig.state / "holder.pid").read_text(encoding="utf-8"))
    try:
        assert out.returncode == 1
        assert "took owner.lock" in out.stderr
        assert (rig.data / "config.json").exists() and (rig.data / "owner.lock").exists()
    finally:
        os.kill(pid, 15)


def test_purge_keeps_owner_lock_and_removes_everything_else(rig: Rig, tmp_path: Path) -> None:
    assert rig.run("--cao-url", "http://127.0.0.1:9890").returncode == 0
    # the record a runtime that owned the folder left (pid, kind, since)
    (rig.data / "owner.lock").write_bytes(b'\n{"pid": 1, "kind": "hermes gateway", "since": 0}\n')
    (rig.data / "ledger.json").write_text("{}", encoding="utf-8")
    (rig.data / "nested").mkdir()
    (rig.data / "nested" / "file").write_text("x", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (rig.data / "a-link").symlink_to(outside)
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 0, out.stderr
    _assert_purged(rig)
    assert outside.is_dir(), "a link in the folder is removed, not followed"


def test_a_runtime_that_opened_owner_lock_before_the_purge_shares_it_after(rig: Rig) -> None:
    # a runtime paused between its open of owner.lock and its flock, while the purge runs
    assert rig.run("--cao-url", "http://127.0.0.1:9890").returncode == 0
    early = os.open(rig.data / "owner.lock", os.O_RDWR)
    try:
        out = rig.run("--uninstall", "--purge-data")
        assert out.returncode == 0, out.stderr
        fcntl.flock(early, fcntl.LOCK_EX | fcntl.LOCK_NB)  # it resumes, and owns the folder
        late = os.open(rig.data / "owner.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            with pytest.raises(BlockingIOError):  # a later runtime finds that same lock taken
                fcntl.flock(late, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(late)
    finally:
        os.close(early)


def test_cao_url_is_refused_while_a_hermes_process_holds_the_owner_lock(rig: Rig) -> None:
    rig.data.mkdir(parents=True)
    (rig.data / "config.json").write_text('{"cao_url": "http://127.0.0.1:9889"}', encoding="utf-8")
    holder = _hold(rig.data / "owner.lock")
    try:
        before = rig.snapshot()
        out = rig.run("--cao-url", "http://127.0.0.1:9890")
        assert out.returncode == 2
        assert f"pid {holder.pid}" in out.stderr and "Settings" in out.stderr
        assert rig.snapshot() == before
        assert not any("plugins enable" in c for c in rig.calls())
    finally:
        holder.kill()
        holder.wait(timeout=30)
    out = rig.run("--cao-url", "http://127.0.0.1:9890")
    assert out.returncode == 0, out.stderr
    config = json.loads((rig.data / "config.json").read_text(encoding="utf-8"))
    assert config["cao_url"] == "http://127.0.0.1:9890"


def _held(path: Path) -> bool:
    """Whether another process holds ``path`` locked (a non-blocking flock that is given up at once)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)  # closing it gives up a lock this probe took
    return False


def test_the_settings_write_holds_the_owner_lock(rig: Rig) -> None:
    """While the installer writes config.json, a runtime that starts cannot take the lock."""
    rig.data.mkdir(parents=True)
    fifo = rig.data / "config.json"
    # the installer reads the settings only once it holds the lock, and its read of this FIFO
    # waits for us: a writer can open it only then, so the probe never races the lock
    os.mkfifo(fifo)
    proc = subprocess.Popen(
        [BASH, str(INSTALL), "--cao-url", "http://127.0.0.1:9890"],
        env=rig.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:  # succeeds once the installer has the FIFO open for its first read
                writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError as exc:
                assert exc.errno == errno.ENXIO, exc
            assert proc.poll() is None, proc.communicate()[1]
            assert time.monotonic() < deadline, "the installer never read config.json"
            time.sleep(0.05)
        try:
            assert _held(
                rig.data / "owner.lock"
            ), "the installer reads the settings without the lock"
            os.write(writer, b"{}\n")
            # later reads find a plain file with the same settings; this read ends when we close
            plain = rig.data / "config.json.plain"
            plain.write_text("{}\n", encoding="utf-8")
            os.replace(plain, fifo)
        finally:
            os.close(writer)
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
        saved = json.loads(fifo.read_text(encoding="utf-8"))  # now the saved file
        assert saved["cao_url"] == "http://127.0.0.1:9890"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)


def test_cao_url_warns_when_the_environment_names_another_address(rig: Rig) -> None:
    out = rig.run("--cao-url", "http://127.0.0.1:9890", CAO_SHELF_CAO_URL="http://127.0.0.1:9999")
    assert out.returncode == 0, out.stderr
    text = " ".join(out.stderr.split())
    assert "CAO_SHELF_CAO_URL" in text and "http://127.0.0.1:9999" in text
    assert "before config.json" in text


def test_no_warning_without_the_environment_variable(rig: Rig) -> None:
    out = rig.run("--cao-url", "http://127.0.0.1:9890")
    assert out.returncode == 0, out.stderr
    assert "CAO_SHELF_CAO_URL" not in out.stderr


@needs_file_modes
@pytest.mark.parametrize("step", ["mkdir", "plugin-link", "settings", "uninstall-rm"])
def test_each_failed_file_step_says_what_is_in_place(rig: Rig, step: str) -> None:
    args: list[str] = []
    if step == "mkdir":
        rig.hermes_home.mkdir(parents=True)
        locked = rig.hermes_home
        expected = f"could not create {rig.hermes_home}/plugins"
    elif step == "plugin-link":
        (rig.hermes_home / "plugins").mkdir(parents=True)
        locked = rig.hermes_home / "plugins"
        expected = f"could not link {rig.plugin_link}"
    elif step == "settings":
        rig.data.mkdir(parents=True)
        (rig.data / "owner.lock").write_text("\n", encoding="utf-8")
        locked = rig.data
        args = ["--cao-url", "http://127.0.0.1:9890"]
        expected = f"could not save the CAO address in {rig.data / 'config.json'}"
    else:
        assert rig.run().returncode == 0
        locked = rig.hermes_home / "plugins"
        args = ["--uninstall"]
        expected = f"could not remove {rig.plugin_link}. The plugin is disabled"
    locked.chmod(0o500)
    try:
        out = rig.run(*args)
    finally:
        locked.chmod(0o700)
    assert out.returncode == 1, out.stderr
    assert expected in " ".join(out.stderr.split())
    assert "Nothing else was changed" in out.stderr or step == "uninstall-rm"


def test_no_warning_when_the_environment_names_the_same_address_spelled_otherwise(rig: Rig) -> None:
    out = rig.run("--cao-url", "http://127.0.0.1:9890", CAO_SHELF_CAO_URL="http://127.0.0.1:9890/")
    assert out.returncode == 0, out.stderr
    assert "CAO_SHELF_CAO_URL" not in out.stderr


def test_no_warning_for_an_environment_address_hermes_refuses(rig: Rig) -> None:
    # the backend ignores a CAO_SHELF_CAO_URL its check refuses, and uses the saved address
    out = rig.run("--cao-url", "http://127.0.0.1:9890", CAO_SHELF_CAO_URL="https://example.com")
    assert out.returncode == 0, out.stderr
    assert "CAO_SHELF_CAO_URL" not in out.stderr


def test_cao_url_is_refused_when_the_owner_lock_cannot_be_tested(rig: Rig, tmp_path: Path) -> None:
    rig.data.mkdir(parents=True)
    target = tmp_path / "elsewhere.lock"
    target.write_text("", encoding="utf-8")
    (rig.data / "owner.lock").symlink_to(target)  # the lock does not follow a link
    before = rig.snapshot()
    out = rig.run("--cao-url", "http://127.0.0.1:9890")
    assert out.returncode == 2
    text = " ".join(out.stderr.split())
    assert "--cao-url refused: cannot tell whether a Hermes process holds" in text
    assert "ELOOP" in text and "Nothing was changed" in text
    assert rig.snapshot() == before
    assert not any("plugins" in c for c in rig.calls())


@pytest.mark.parametrize(
    "args", [("--cao-url", "http://127.0.0.1:9890"), ("--uninstall", "--purge-data")]
)
def test_a_data_dir_override_is_refused_for_the_settings_and_the_purge(
    rig: Rig, tmp_path: Path, args: tuple[str, ...]
) -> None:
    assert rig.run("--cao-url", "http://127.0.0.1:9891").returncode == 0
    other = tmp_path / "other-data"
    other.mkdir()
    before, calls = rig.snapshot(), rig.calls()
    out = rig.run(*args, CAO_SHELF_DATA_DIR=str(other))
    assert out.returncode == 2
    text = " ".join(out.stderr.split())
    assert f"refused: CAO_SHELF_DATA_DIR is set ({other})" in text and "Nothing was changed" in text
    assert rig.snapshot() == before and rig.calls() == calls
    # Kiro Crew's own runs ignore the override, as the plugin does
    out = rig.run(*args, CAO_SHELF_DATA_DIR=str(other), KIROCREW_SPAWNED="1")
    assert out.returncode == 0, out.stderr


def test_a_data_dir_override_does_not_stop_a_plain_install(rig: Rig, tmp_path: Path) -> None:
    out = rig.run(CAO_SHELF_DATA_DIR=str(tmp_path / "other-data"))
    assert out.returncode == 0, out.stderr


def _wait_for(path: Path, proc: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 30
    while not path.exists():
        assert proc.poll() is None, "the first installer ended early"
        assert time.monotonic() < deadline, f"{path.name} never appeared"
        time.sleep(0.05)


def test_a_second_installer_is_refused_while_one_runs(rig: Rig, tmp_path: Path) -> None:
    other = _checkout(tmp_path / "other")
    first = subprocess.Popen(
        [BASH, str(INSTALL)],
        env={**rig.env, "STUB_BLOCK": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for(rig.state / "blocked", first)  # in its enable: its plugin link is in place
        before, calls = rig.snapshot(), rig.calls()
        for args in (("--replace",), ("--uninstall", "--purge-data")):
            out = rig.run(*args, install=other / "install.sh")
            assert out.returncode == 2, out.stderr
            text = " ".join(out.stderr.split())
            assert (
                f"another install.sh is installing or removing CAO Shelf in {rig.hermes_home}"
                in text
            )
            assert rig.snapshot() == before
        assert rig.calls()[len(calls) :] == ["--version"], "no hermes plugins command ran"
    finally:
        (rig.state / "go").touch()
        _, err = first.communicate(timeout=60)
    assert first.returncode == 0, err
    assert rig.plugin_link.resolve() == HERMES_DIR
    assert rig.desktop.resolve() == HERMES_DIR / "desktop"


def test_a_killed_installer_keeps_the_lock_until_its_hermes_command_ends(rig: Rig) -> None:
    first = subprocess.Popen(
        [BASH, str(INSTALL)],
        env={**rig.env, "STUB_BLOCK": "1"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        _wait_for(rig.state / "blocked", first)
        first.kill()  # kill -9 of the installer; its hermes enable (the stub) still runs
        first.wait(timeout=30)
        before = rig.snapshot()
        out = rig.run("--uninstall")
        assert out.returncode == 2, out.stderr
        assert "another install.sh" in out.stderr, "the enable in flight still holds the lock"
        assert rig.snapshot() == before
    finally:
        (rig.state / "go").touch()
    # once that enable has ended, the lock is free: no lock is left behind
    deadline = time.monotonic() + 30
    while True:
        out = rig.run("--uninstall")
        if out.returncode != 2 or "another install.sh" not in out.stderr:
            break
        assert time.monotonic() < deadline, "the lock outlived the hermes command"
        time.sleep(0.1)
    assert out.returncode == 0, out.stderr
    plugin_calls = [c for c in rig.calls() if "plugins" in c]
    assert plugin_calls[-2:] == [
        "--profile default plugins enable cao-shelf",
        "--profile default plugins disable cao-shelf",
    ], "the uninstall's disable runs after the surviving enable, not before it"
    assert not (rig.state / "enabled").exists()


def test_after_a_purge_no_settings_are_said_to_stay(rig: Rig) -> None:
    assert rig.run("--cao-url", "http://127.0.0.1:9890").returncode == 0
    assert rig.run("--uninstall", "--purge-data").returncode == 0
    assert rig.run().returncode == 0
    out = rig.run("--uninstall")
    assert out.returncode == 0, out.stderr
    assert "Settings and history stay" not in out.stdout, "the folder holds only owner.lock"


def test_uninstall_without_a_hermes_home_ends_at_once(rig: Rig) -> None:
    assert not rig.hermes_home.exists()
    out = rig.run("--uninstall", "--purge-data")
    assert out.returncode == 0, out.stderr
    assert f"{rig.hermes_home} does not exist. Nothing to remove." in out.stdout
    assert not rig.hermes_home.exists() and rig.calls() == []


def test_a_legacy_page_link_to_another_checkout_anywhere_follows_the_ownership_rule(
    rig: Rig, tmp_path: Path
) -> None:
    # another checkout's plugin folder that is not at a */cao-shelf/hermes path
    other = _plugin_folder(tmp_path / "checkout" / "hermes")
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to(other / "desktop" / "plugin.js")
    out = rig.run()
    assert out.returncode == 2
    text = " ".join(out.stderr.split())
    assert "not to this checkout" in text and "--replace" in text
    out = rig.run("--replace")
    assert out.returncode == 0, out.stderr
    assert rig.desktop.resolve() == HERMES_DIR / "desktop"
    [backup] = rig.backups()
    assert (backup / "plugin.js").resolve() == other / "desktop" / "plugin.js"


def test_a_legacy_page_link_through_another_path_to_this_checkout_is_ours(
    rig: Rig, tmp_path: Path
) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(HERMES_DIR)
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to(alias / "desktop" / "plugin.js")
    out = rig.run()
    assert out.returncode == 0, out.stderr
    assert rig.desktop.resolve() == HERMES_DIR / "desktop"


def test_a_stale_legacy_page_link_elsewhere_is_still_not_ours(rig: Rig, tmp_path: Path) -> None:
    page = tmp_path / "someone" / "page.js"
    page.parent.mkdir(parents=True)
    page.write_text("//\n", encoding="utf-8")
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to(page)
    out = rig.run()
    assert out.returncode == 2
    assert "holds other files" in out.stderr


@needs_file_modes
def test_a_failed_removal_without_hermes_does_not_say_the_plugin_is_disabled(rig: Rig) -> None:
    assert rig.run().returncode == 0
    (rig.bin / "hermes").unlink()
    plugins = rig.hermes_home / "plugins"
    plugins.chmod(0o500)
    try:
        out = rig.run("--uninstall")
    finally:
        plugins.chmod(0o700)
    assert out.returncode == 1
    text = " ".join(out.stderr.split())
    assert "could not remove" in text and "The plugin is not disabled" in text
    assert "The plugin is disabled" not in text


@needs_file_modes
def test_a_failed_removal_after_a_failed_stale_disable_says_it_is_not_disabled(
    rig: Rig, tmp_path: Path
) -> None:
    rig.plugin_link.parent.mkdir(parents=True)
    rig.plugin_link.symlink_to(tmp_path / "moved-away" / "hermes")
    plugins = rig.hermes_home / "plugins"
    plugins.chmod(0o500)
    try:
        out = rig.run("--uninstall", STUB_FAIL="disable")
    finally:
        plugins.chmod(0o700)
    assert out.returncode == 1
    text = " ".join(out.stderr.split())
    assert "The plugin is not disabled" in text and "The plugin is disabled" not in text


@needs_file_modes
def test_a_failed_purge_without_hermes_does_not_say_the_plugin_is_disabled(rig: Rig) -> None:
    assert rig.run("--cao-url", "http://127.0.0.1:9890").returncode == 0
    (rig.bin / "hermes").unlink()
    stuck = rig.data / "stuck"
    stuck.mkdir()
    (stuck / "file").write_text("x", encoding="utf-8")
    stuck.chmod(0o500)  # its file cannot be removed
    try:
        out = rig.run("--uninstall", "--purge-data")
    finally:
        stuck.chmod(0o700)
    assert out.returncode == 1
    text = " ".join(out.stderr.split())
    assert f"could not remove {rig.data}" in text
    assert "The plugin is not disabled" in text and "The plugin is disabled" not in text


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        "[1, 2]",
        '{"cao_url": "http://example.com:9889"}',
        '{"warm_hours": 10, "stale_hours": 5}',
    ],
    ids=["not-json", "not-an-object", "refused-address", "warm-above-stale"],
)
def test_cao_url_is_refused_when_the_saved_settings_do_not_load(rig: Rig, text: str) -> None:
    rig.data.mkdir(parents=True)
    config = rig.data / "config.json"
    config.write_text(text, encoding="utf-8")
    before = config.read_bytes()
    out = rig.run("--cao-url", "http://127.0.0.1:9890")
    assert out.returncode == 2, out.stderr
    msg = " ".join(out.stderr.split())
    assert f"--cao-url refused: {config} could not be read:" in msg
    assert "Nothing was changed: fix or remove that file" in msg
    assert config.read_bytes() == before, "the settings file is left as it was"
    assert not rig.plugin_link.exists() and not any("plugins" in c for c in rig.calls())


@needs_file_modes
def test_cao_url_is_refused_when_the_saved_settings_cannot_be_read(rig: Rig) -> None:
    rig.data.mkdir(parents=True)
    config = rig.data / "config.json"
    config.write_text('{"persist_history": false}', encoding="utf-8")
    config.chmod(0)
    try:
        out = rig.run("--cao-url", "http://127.0.0.1:9890")
    finally:
        config.chmod(0o600)
    assert out.returncode == 2, out.stderr
    assert "could not be read: EACCES" in " ".join(out.stderr.split())
    assert config.read_text(encoding="utf-8") == '{"persist_history": false}'


def test_cao_url_keeps_the_other_saved_settings(rig: Rig) -> None:
    rig.data.mkdir(parents=True)
    (rig.data / "config.json").write_text('{"persist_history": false}', encoding="utf-8")
    assert rig.run("--cao-url", "http://127.0.0.1:9890").returncode == 0
    saved = json.loads((rig.data / "config.json").read_text(encoding="utf-8"))
    assert saved["persist_history"] is False and saved["cao_url"] == "http://127.0.0.1:9890"


RECREATE_MV = r"""#!/bin/sh
# mv, then what a running Hermes reconcile does when the page folder is gone: it copies the
# enabled plugin's page there again, with its package marker
"$REAL_MV" "$@" || exit $?
mkdir "$STUB_RECREATE" && printf '// a copy\n' >"$STUB_RECREATE/plugin.js" &&
  printf '{"package": "cao-shelf"}\n' >"$STUB_RECREATE/.hermes-package.json"
"""


def test_a_page_folder_made_again_during_the_install_is_not_linked_into(rig: Rig) -> None:
    _hermes_copy(rig.desktop)
    mv = rig.bin / "mv"
    mv.write_text(RECREATE_MV, encoding="utf-8")
    mv.chmod(0o755)
    real_mv = shutil.which("mv", path="/usr/bin:/bin") or "/bin/mv"
    out = rig.run(REAL_MV=real_mv, STUB_RECREATE=str(rig.desktop))
    assert out.returncode == 1, out.stderr
    msg = " ".join(out.stderr.split())
    assert f"{rig.desktop} is not the page link: a running Hermes made that folder again" in msg
    assert "Quit the Hermes desktop app too, then run this again" in msg
    assert rig.desktop.is_dir() and not rig.desktop.is_symlink()
    assert not (rig.desktop / "desktop").exists() and not (rig.desktop / "desktop").is_symlink()
    assert sorted(p.name for p in rig.desktop.iterdir()) == [".hermes-package.json", "plugin.js"]
    assert "CAO Shelf is installed" not in out.stdout
    # with Hermes quit (no reconcile), a second run moves the copy aside and links the page
    mv.unlink()
    out = rig.run()
    assert out.returncode == 0, out.stderr
    assert rig.desktop.is_symlink() and rig.desktop.resolve() == HERMES_DIR / "desktop"
    assert len(rig.backups()) == 2


def test_uninstall_leaves_a_legacy_link_to_a_page_that_is_not_cao_shelf(
    rig: Rig, tmp_path: Path
) -> None:
    page = tmp_path / "someone" / "page.js"
    page.parent.mkdir(parents=True)
    page.write_text("//\n", encoding="utf-8")
    rig.desktop.mkdir(parents=True)
    (rig.desktop / "plugin.js").symlink_to(page)
    rig.plugin_link.parent.mkdir(parents=True)
    rig.plugin_link.symlink_to(HERMES_DIR)
    out = rig.run("--uninstall")
    assert out.returncode == 0, out.stderr
    assert (rig.desktop / "plugin.js").is_symlink(), "install leaves it too: it is the user's page"
    assert "a page that is not CAO Shelf's" in " ".join(out.stderr.split())
    assert f"Left {rig.desktop} (its plugin.js links to another page)." in out.stdout
    assert not rig.plugin_link.is_symlink()
