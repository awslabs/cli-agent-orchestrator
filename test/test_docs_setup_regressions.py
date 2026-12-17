"""Guards for instructions that can mislead a first CAO installation."""

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

SETUP = Path(__file__).resolve().parents[1] / "docs/setup"


def test_codex_exported_key_can_reach_pane() -> None:
    guide = (SETUP / "providers.md").read_text()
    assert "exported `OPENAI_API_KEY` doesn't reach a CAO pane" not in guide
    assert "Only the allowlist reaches a pane" not in guide
    assert "tmux server's global environment" in guide


def test_install_rule_names_only_install_steps() -> None:
    guide = (SETUP / "install.md").read_text()
    assert "installing anything (steps 2 and 3)" in guide


def test_install_preflight_requires_python3_on_path() -> None:
    guide = (SETUP / "install.md").read_text()
    prerequisites = guide.split("- **Prerequisites:**", 1)[1].split("\n- **", 1)[0]
    preflight = guide.split("## 1. Preflight", 1)[1].split("## 2.", 1)[0]
    assert "`python3` on `PATH`" in prerequisites
    assert "command -v python3" in preflight
    assert "python3 missing: stop and ask" in preflight
    assert "`python3` on `PATH`" in (SETUP / "providers.md").read_text()


def test_install_preview_only_excludes_providers_without_a_gate() -> None:
    install = (SETUP / "install.md").read_text()
    providers = (SETUP / "providers.md").read_text()
    phrase = "Providers without this confirmation gate, such as `mock_cli`"
    assert phrase in " ".join(install.split())
    assert phrase in " ".join(providers.split())
    assert "Other ids, such as `mock_cli`" not in install
    assert "other ids such as `mock_cli`" not in providers


def test_install_profile_undo_covers_every_provider() -> None:
    guide = (SETUP / "install.md").read_text()
    install = guide.split("## 8. Install", 1)[1].split("## 9.", 1)[0]
    undo = guide.split("## 12. Stop", 1)[1].split("## Symptom", 1)[0]
    assert "For every provider" in install
    assert "backup and post-install hash procedure" in " ".join(install.split())
    assert "For every provider" in undo
    assert "hash-guarded undo" in undo


def test_install_claude_undo_describes_when_settings_file_is_removed() -> None:
    install = (SETUP / "install.md").read_text()
    providers = (SETUP / "providers.md").read_text()
    undo = install.split("4. **Undo the Claude Code key**", 1)[1].split("5. **", 1)[0]
    key_undo = providers.split("## Claude settings undo", 1)[1]
    assert 'if not state["file_existed"] and not data:' in key_undo
    assert "settings.unlink()" in key_undo
    assert "did not exist before CAO" in undo
    assert "empty after removing the key" in undo


def test_kiro_directory_override_check_precedes_backup() -> None:
    guide = (SETUP / "providers.md").read_text()
    backup = guide.split("## 5. Launch under CAO", 1)[1].split("Immediately after install", 1)[0]
    before_backup, marker, _ = backup.partition('SETTINGS="$(cao config path)"')
    assert marker
    assert "CAO_AGENTS_DIR" in before_backup
    assert "KIRO_HOME" in before_backup
    assert "ENVIRON" in before_backup
    assert 'if [ -n "$SET_KIRO_DIR_NAMES" ]; then' in before_backup
    assert "stop and ask" in before_backup.split("ENVIRON", 1)[1]
    assert "exit 1" in before_backup.split("ENVIRON", 1)[1]


def _requests_unverified_provider_handoff(section: str) -> bool:
    prose = " ".join(section.replace("`", "").split())
    return bool(
        re.search(r"\$(?:PATH\b|\{PATH\})|\bprintenv\s+['\"]?PATH\b", prose)
        or re.search(
            r"\b(?:paste|relay|share|send|report)\b[^.]*"
            r"\b(?:(?-i:PATH)|initial lookup|(?:first|initial) command -v)\b",
            prose,
            re.I,
        )
        or "use the path value the user recorded" in prose.lower()
        or re.search(r"\buse\b[^.]*\b(?-i:PATH)\b[^.]*\brecorded\b", prose, re.I)
        or re.search(r"\buse the (?:agent's )?command -v result\b", prose, re.I)
    )


def test_option_a_keeps_provider_check_operator_local() -> None:
    guide = (SETUP / "install.md").read_text()
    option_a_start = guide.index("- **A. In a terminal")
    option_a = guide[option_a_start:].split("- **B. In the background", 1)[0]
    server_check = guide.split("## 7. Check", 1)[1].split("## 8.", 1)[0].partition("\n")[2]
    option_a = re.sub(r"^\s*> ?", "", option_a, flags=re.MULTILINE)
    server_check = re.sub(r"^\s*> ?", "", server_check, flags=re.MULTILINE)
    blocks = re.findall(r"^```bash\n(.*?)^```", option_a, re.MULTILINE | re.DOTALL)
    assert len(blocks) == 1
    commands = [line.partition("#")[0].strip() for line in blocks[0].splitlines()]
    # The provider step 4 lookup and its detached check session come before the server.
    assert [command for command in commands if command] == [
        "hash -r",
        "command -v '<provider CLI>'",
        "tmux new-session -d -s '<name>' -c '<working-directory>' -e \"PATH=$PATH\"",
        "cao-server",
    ]
    report = " ".join(server_check.split())
    assert "The operator compares" in report
    assert "Ask only whether the two lookups agree." in report

    # The pinned block passes PATH to tmux without displaying it; check only the prose.
    option_a_prose = re.sub(r"^```bash\n.*?^```", "", option_a, flags=re.MULTILINE | re.DOTALL)
    for section in (option_a_prose, server_check):
        assert not _requests_unverified_provider_handoff(section)


@pytest.mark.parametrize(
    "handoff",
    [
        "Ask the user to paste the `PATH` from the server's launch terminal",
        "Ask the user to paste the `PATH`",
        "Use the value of `PATH` recorded by the operator",
        "Ask the user to send the result of the first `command -v`",
        "Use the path value the user recorded.",
    ],
)
def test_install_handoff_guard_rejects_equivalent_wording(handoff: str) -> None:
    assert _requests_unverified_provider_handoff(handoff)


def test_install_lead_ins_follow_prerequisites() -> None:
    guide = (SETUP / "install.md").read_text()
    install = guide.split("## 8. Install", 1)[1].split("## 9.", 1)[0]
    preview = guide.split("## 9.", 1)[1].split("## 10.", 1)[0]
    assert install.index("run its backup block") < install.index("from step 5:")
    assert preview.index("Follow [the key-only capture procedure]") < preview.index(
        "`--auto-approve` doesn't change the policy:"
    )


def test_backup_folder_is_new_and_private() -> None:
    guide = (SETUP / "providers.md").read_text()
    backup = guide.split("CAO_HOME=", 1)[1].split("Choose the provider id", 1)[0]
    assert 'mkdir -m 700 "$BACKUP_DIR"' in backup
    assert 'chmod 700 "$BACKUP_DIR"' not in backup


def test_install_hash_block_does_not_launch_early() -> None:
    guide = (SETUP / "providers.md").read_text()
    hash_section = guide.split("Immediately after install", 1)[1]
    block = hash_section.split("```bash\n", 1)[1].split("\n```", 1)[0]
    assert "shasum" not in block
    assert "cao launch" not in block
    assert "HASHES_OK=0" in block
    assert "HASHES_OK=1" in block
    assert 'test "$HASHES_OK" = 1 && cao launch' in hash_section


def test_busy_terminal_resends_smoke_test() -> None:
    guide = (SETUP / "install.md").read_text()
    busy = guide.split("Terminal ... is currently processing.", 1)[1].split("\n-", 1)[0]
    assert "idle or completed" in busy
    assert "`cao session send`" in busy


def test_hash_recording_guards_preview_and_partial_files() -> None:
    guide = (SETUP / "providers.md").read_text()
    hash_block = guide.split("Immediately after install", 1)[1].split(
        "For the three documented ids", 1
    )[0]
    assert (
        '''python3 -c 'import hashlib, sys; from pathlib import Path; print(hashlib.sha256(Path(sys.argv[1]).read_bytes()).hexdigest())' "$source" > "$temporary"'''
        in hash_block
    )
    assert "temporary" in hash_block
    assert 'hash_file "$CAO_HOME/$NAME" "$BACKUP_DIR/$LABEL.sha256" || exit 1' in hash_block
    assert ") && HASHES_OK=1" in hash_block
    assert 'test "$HASHES_OK" = 1 && cao launch' in hash_block


@pytest.mark.parametrize("scenario", ["success", "failed_hash", "existing_hash", "missing_file"])
def test_hash_block_only_previews_after_success(tmp_path: Path, scenario: str) -> None:
    guide = (SETUP / "providers.md").read_text()
    hash_section = guide.split("Immediately after install", 1)[1]
    block = hash_section.split("```bash\n", 1)[1].split("\n```", 1)[0]
    preview = hash_section.split("Only in this standalone provider flow", 1)[1]
    preview = preview.split("```bash\n", 1)[1].split("\n```", 1)[0]
    home = tmp_path / "home"
    backup = tmp_path / "backup"
    binaries = tmp_path / "bin"
    for directory in (home / "agent-store", home / "agent-context", backup, binaries):
        directory.mkdir(parents=True)
    for directory in ("agent-store", "agent-context"):
        (home / directory / "code_supervisor.md").write_text("profile\n")
    if scenario == "missing_file":
        (home / "agent-store" / "code_supervisor.md").unlink()
    if scenario == "existing_hash":
        (backup / "agent-store-code_supervisor.md.sha256").write_text("existing\n")
    if scenario == "failed_hash":
        python3 = binaries / "python3"
        python3.write_text("#!/bin/sh\nexit 7\n")
        python3.chmod(0o755)
    launch = binaries / "cao"
    launch.write_text("#!/bin/sh\nprintf 'LAUNCH_REACHED\\n'\n")
    launch.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
        "BACKUP_DIR": str(backup),
        "CAO_HOME": str(home),
        "PROVIDER": "codex",
    }
    result = subprocess.run(
        ["bash", "-c", block + "\n" + preview], capture_output=True, text=True, env=environment
    )
    hash_file = backup / "agent-store-code_supervisor.md.sha256"
    if scenario == "success":
        assert result.returncode == 0
        assert "LAUNCH_REACHED" in result.stdout
        assert re.fullmatch(r"[0-9a-f]{64}\n", hash_file.read_text())
    else:
        assert result.returncode != 0
        assert "LAUNCH_REACHED" not in result.stdout
        assert "stop and ask" in result.stdout
        if scenario == "existing_hash":
            assert hash_file.read_text() == "existing\n"
        else:
            assert not hash_file.exists()


def _bash_fence(page: str, start: str, end: str | None = None, index: int = 0) -> str:
    """Return the index-th ```bash fence after ``start`` (and before ``end``) in a setup page."""
    section = (SETUP / page).read_text().split(start, 1)[1]
    if end is not None:
        section = section.split(end, 1)[0]
    blocks = re.findall(r"^```bash\n(.*?)^```", section, re.MULTILINE | re.DOTALL)
    return blocks[index]


def _drop_placeholders(block: str, *names: str) -> str:
    """Remove ``NAME='<placeholder>'`` lines so the test passes those names in the environment."""
    for name in names:
        block, count = re.subn(rf"^{name}='<[^'\n]*>'\n", "", block, flags=re.MULTILINE)
        assert count == 1, name
    return block


def _stub(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def _settings_env(tmp_path: Path, reported: Path) -> dict[str, str]:
    """A scratch HOME and a stub ``cao`` whose ``cao config path`` prints ``reported``."""
    home = tmp_path / "home"
    stubs = tmp_path / "stubs"
    home.mkdir(exist_ok=True)
    stubs.mkdir(exist_ok=True)
    _stub(
        stubs, "cao", '[ "$1 $2" = "config path" ] || exit 9\nprintf \'%s\\n\' "$STUB_SETTINGS"\n'
    )
    return {
        **os.environ,
        "HOME": str(home),
        "PATH": str(stubs) + os.pathsep + os.environ["PATH"],
        "STUB_SETTINGS": str(reported),
    }


def _run_settings_backup(environment: dict[str, str]) -> Path:
    block = _bash_fence("snippets.md", "## Back up `settings.json`")
    result = subprocess.run(["bash", "-c", block], capture_output=True, text=True, env=environment)
    assert result.returncode == 0, result.stderr
    artifact = re.search(r"(?:backup|absence marker): (\S+)$", result.stdout.strip())
    assert artifact
    return Path(artifact.group(1))


def _run_settings_undo(environment: dict[str, str], artifact: Path) -> subprocess.CompletedProcess:
    block = _bash_fence("snippets.md", "**For Undo,**")
    block = _drop_placeholders(
        block.replace("(\n", '(\nARTIFACT="$TEST_ARTIFACT"\n', 1), "ARTIFACT"
    )
    return subprocess.run(
        ["bash", "-c", block],
        capture_output=True,
        text=True,
        env={**environment, "TEST_ARTIFACT": str(artifact)},
    )


@pytest.mark.parametrize("scenario", ["bak", "absent"])
def test_settings_whole_file_undo_restores_from_the_backup_artifact(
    tmp_path: Path, scenario: str
) -> None:
    settings = tmp_path / "cao" / "settings.json"
    settings.parent.mkdir()
    if scenario == "bak":
        settings.write_text('{"before": true}\n')
    environment = _settings_env(tmp_path, settings)
    artifact = _run_settings_backup(environment)
    assert re.fullmatch(rf"settings\.json\.{scenario}\.[A-Za-z0-9]{{8}}", artifact.name)
    settings.write_text('{"after": true}\n')

    result = _run_settings_undo(environment, artifact)

    assert result.returncode == 0, result.stderr
    if scenario == "bak":
        assert settings.read_text() == '{"before": true}\n'
        assert "restored settings.json at" in result.stdout
    else:
        assert not settings.exists()
        assert "removed settings.json at" in result.stdout


@pytest.mark.parametrize(
    "scenario",
    ["mismatched_config_path", "failed_config_path", "non_empty_marker", "unprinted_artifact"],
)
def test_settings_whole_file_undo_stops_when_the_record_does_not_hold(
    tmp_path: Path, scenario: str
) -> None:
    settings = tmp_path / "cao" / "settings.json"
    settings.parent.mkdir()
    environment = _settings_env(tmp_path, settings)
    artifact = _run_settings_backup(environment)
    settings.write_text('{"after": true}\n')
    if scenario == "mismatched_config_path":
        # The shell's cao now reports another CAO home's settings.json.
        other = tmp_path / "other" / "settings.json"
        other.parent.mkdir()
        environment["STUB_SETTINGS"] = str(other)
    elif scenario == "failed_config_path":
        _stub(tmp_path / "stubs", "cao", "exit 3\n")
    elif scenario == "non_empty_marker":
        artifact.write_text("not empty\n")
    else:
        artifact = artifact.with_name("settings.json.absent.notprint")

    result = _run_settings_undo(environment, artifact)

    assert result.returncode != 0
    assert "stop" in result.stderr
    assert settings.read_text() == '{"after": true}\n'


def _start_fake_listener(
    tmp_path: Path, entry_name: str, service: str
) -> tuple[subprocess.Popen, int]:
    """Run a loopback /health listener as ``<venv python> <tmp>/<entry_name>``."""
    entry = tmp_path / "server" / entry_name
    entry.parent.mkdir()
    entry.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "class Health(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        body = json.dumps({'status': 'ok', 'service': sys.argv[2]}).encode()\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "    def log_message(self, *args):\n"
        "        pass\n"
        "server = HTTPServer(('127.0.0.1', 0), Health)\n"
        "with open(sys.argv[1], 'w') as port_file:\n"
        "    port_file.write(str(server.server_address[1]))\n"
        "server.serve_forever()\n"
    )
    entry.chmod(0o755)
    port_file = tmp_path / "port"
    process = subprocess.Popen([sys.executable, str(entry), str(port_file), service])
    for _ in range(100):
        if port_file.exists() and port_file.read_text():
            return process, int(port_file.read_text())
        time.sleep(0.05)
    process.kill()
    pytest.fail("fake listener did not start")


@pytest.mark.skipif(
    shutil.which("lsof") is None or not (Path(sys.executable).parent / "cao").is_file(),
    reason="needs lsof and the venv's cao entry point",
)
@pytest.mark.parametrize(
    "scenario", ["verified", "other_cli_on_path", "not_cao_health", "not_a_cao_server_entry"]
)
def test_find_cao_python_confirms_the_listener_interpreter(tmp_path: Path, scenario: str) -> None:
    block = _bash_fence("snippets.md", "## Find the server's Python")
    listener, port = _start_fake_listener(
        tmp_path,
        "fake-server" if scenario == "not_a_cao_server_entry" else "cao-server",
        "something-else" if scenario == "not_cao_health" else "cli-agent-orchestrator",
    )
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    venv_bin = Path(sys.executable).parent
    if scenario == "other_cli_on_path":
        _stub(stubs, "cao", "exit 0\n")
    else:
        (stubs / "cao").symlink_to(venv_bin / "cao")
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("CAO_DISCOVERY")
    }
    environment.update(
        HOME=str(tmp_path / "home"),
        PATH=str(stubs) + os.pathsep + os.environ["PATH"],
        CAO_API_PORT=str(port),
    )
    try:
        result = subprocess.run(
            ["bash", "-c", block + '\nprintf "CAO_PY=%s\\n" "${CAO_PY:-unset}"'],
            capture_output=True,
            text=True,
            env=environment,
            timeout=60,
        )
    finally:
        listener.kill()
        listener.wait()

    if scenario == "verified":
        assert f"CAO /health verified on port {port}" in result.stdout, result.stderr
        assert f"CAO_PY={venv_bin.resolve() / Path(sys.executable).name}\n" in result.stdout
        lines = result.stdout.splitlines()
        assert lines[-3] == lines[-2] == str((venv_bin / "cao").resolve())
    else:
        assert "stop" in result.stderr
        assert "CAO /health verified" not in result.stdout
        assert "CAO_PY=unset" in result.stdout
        expected = {
            "other_cli_on_path": "could not match the cao CLI and server's Python",
            "not_cao_health": "/health did not identify a healthy CAO server",
            "not_a_cao_server_entry": "could not confirm the listener's cao-server entry point",
        }[scenario]
        assert expected in result.stderr


PROFILE_FILES = ("agent-store/code_supervisor.md", "agent-context/code_supervisor.md")


def _profile_run(tmp_path: Path, scenario: str) -> tuple[subprocess.CompletedProcess, Path, Path]:
    """Run step 5's backup and hash blocks around a fake install, then step 7's Undo."""
    cao_home = tmp_path / "cao"
    backup = tmp_path / "backup"
    (cao_home / "agent-store").mkdir(parents=True)
    (cao_home / "agent-context").mkdir()
    if scenario.startswith("existing"):
        for name in PROFILE_FILES:
            (cao_home / name).write_text("before\n")
    environment = _settings_env(tmp_path, cao_home / "settings.json")
    environment.update(BACKUP_DIR=str(backup), PROVIDER="codex", CAO_HOME=str(cao_home))
    step5 = "## 5. Launch under CAO"
    backup_block = _drop_placeholders(
        _bash_fence("providers.md", step5, "Choose the provider id", index=1),
        "BACKUP_DIR",
        "PROVIDER",
    )
    hash_block = _bash_fence("providers.md", "Immediately after install")
    undo_block = _bash_fence("providers.md", "## 7. Undo")

    def run(block: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-c", block], capture_output=True, text=True, env=environment
        )

    if scenario != "not_backed_up_by_this_run":
        assert run(backup_block).returncode == 0
    else:
        backup.mkdir(mode=0o700)
    for name in PROFILE_FILES:
        (cao_home / name).write_text("installed\n")
    hashed = run(hash_block + '\ntest "$HASHES_OK" = 1')
    assert hashed.returncode == 0, hashed.stdout
    if scenario == "changed_after_install":
        (cao_home / PROFILE_FILES[0]).write_text("edited by the user\n")
    return run(undo_block), cao_home, backup


@pytest.mark.parametrize("scenario", ["existing_profile", "new_profile"])
def test_profile_undo_restores_or_removes_what_this_run_installed(
    tmp_path: Path, scenario: str
) -> None:
    result, cao_home, backup = _profile_run(tmp_path, scenario)

    assert result.returncode == 0, result.stderr
    assert "guarded undo complete" in result.stdout
    for name in PROFILE_FILES:
        if scenario == "existing_profile":
            assert (cao_home / name).read_text() == "before\n"
        else:
            assert not (cao_home / name).exists()
    assert not backup.exists()


@pytest.mark.parametrize("scenario", ["not_backed_up_by_this_run", "changed_after_install"])
def test_profile_undo_refuses_files_it_cannot_vouch_for(tmp_path: Path, scenario: str) -> None:
    result, cao_home, backup = _profile_run(tmp_path, scenario)

    assert result.returncode != 0
    assert "stop and ask" in result.stderr or "ask the user" in result.stderr
    expected = {
        "not_backed_up_by_this_run": "need a saved copy or absence record",
        "changed_after_install": "later edits detected",
    }[scenario]
    assert expected in result.stderr
    assert (cao_home / PROFILE_FILES[0]).read_text() == (
        "edited by the user\n" if scenario == "changed_after_install" else "installed\n"
    )
    assert (cao_home / PROFILE_FILES[1]).read_text() == "installed\n"
    assert any(backup.iterdir())


PANE_SHELL_STUB = """#!{bash}
# Called as: <shell> -lic SCRIPT _ CLI MARKER
case "${{STUB_SHELL_MODE:-plain}}" in
  banner) printf 'Welcome to the pane\\n' ;;
  no_marker) printf '%s\\n' "$STUB_CLI_PATH"; exit 0 ;;
  function) printf '%s\\n%s\\n' "$5" "$4"; exit 0 ;;
  multi_line) printf '%s\\n%s\\n%s\\n' "$5" "$STUB_CLI_PATH" /not/the/cli; exit 0 ;;
esac
exec {bash} -c "$2" "$3" "$4" "$5"
"""


def _run_pane_block(
    tmp_path: Path, shell: str = "bash", mode: str = "plain", default_command: str = ""
) -> tuple[subprocess.CompletedProcess, Path]:
    """Run providers step 4's pane block under a stub ``tmux`` and a stub pane shell."""
    block = _drop_placeholders(
        _bash_fence("providers.md", "## 4. Check the server and the pane find the same CLI"),
        "CLI",
    )
    stubs, shells, clis = tmp_path / "stubs", tmp_path / "shells", tmp_path / "clis"
    for directory in (stubs, shells, clis, tmp_path / "home"):
        directory.mkdir()
    _stub(
        stubs,
        "tmux",
        '[ "$1 $2 $3 $4" = "show-options -Av -t $TMUX_PANE" ] || exit 9\n'
        'case "$5" in\n'
        "  default-command) printf '%s\\n' \"$STUB_DEFAULT_COMMAND\" ;;\n"
        "  default-shell) printf '%s\\n' \"$STUB_DEFAULT_SHELL\" ;;\n"
        "  *) exit 8 ;;\n"
        "esac\n",
    )
    pane_shell = shells / shell
    pane_shell.write_text(PANE_SHELL_STUB.format(bash=shutil.which("bash")))
    pane_shell.chmod(0o755)
    cli = _stub(clis, "claude", "exit 0\n")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("TMUX")}
    environment.update(
        HOME=str(tmp_path / "home"),
        PATH=os.pathsep.join([str(stubs), str(clis), environment["PATH"]]),
        TMUX_PANE="%1",
        CLI="claude",
        STUB_DEFAULT_COMMAND=default_command,
        STUB_DEFAULT_SHELL=str(pane_shell),
        STUB_SHELL_MODE=mode,
        STUB_CLI_PATH=str(cli),
    )
    result = subprocess.run(
        ["bash", "-c", block], capture_output=True, text=True, env=environment, timeout=30
    )
    return result, cli


@pytest.mark.parametrize(
    ("shell", "mode"),
    [("bash", "plain"), ("zsh", "plain"), ("bash", "banner"), ("bash", "multi_line")],
)
def test_pane_block_prints_only_the_resolved_cli(tmp_path: Path, shell: str, mode: str) -> None:
    result, cli = _run_pane_block(tmp_path, shell=shell, mode=mode)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{cli}\n"


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("default_command", "default-command: set; stop and ask"),
        ("fish_shell", "pane default-shell must be Bash or zsh: stop and ask"),
        ("no_marker", "provider CLI must resolve to an absolute executable path"),
        ("function", "provider CLI must resolve to an absolute executable path"),
    ],
)
def test_pane_block_refuses_an_unverified_pane(
    tmp_path: Path, scenario: str, expected: str
) -> None:
    result, _ = _run_pane_block(
        tmp_path,
        shell="fish" if scenario == "fish_shell" else "bash",
        mode=scenario if scenario in ("no_marker", "function") else "plain",
        default_command="zsh -l" if scenario == "default_command" else "",
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert expected in result.stderr


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs lsof")
@pytest.mark.parametrize("scenario", ["cao_server", "not_a_cao_server_entry", "two_pids"])
def test_wait_for_cao_health_confirms_one_cao_server_listener(
    tmp_path: Path, scenario: str
) -> None:
    block = _bash_fence("snippets.md", "## Restart the server and wait for `/health`")
    listener, port = _start_fake_listener(
        tmp_path,
        "fake-server" if scenario == "not_a_cao_server_entry" else "cao-server",
        "cli-agent-orchestrator",
    )
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    if scenario == "two_pids":
        # lsof reports a second PID; ps accepts the list, so only the single-PID check refuses it.
        _stub(stubs, "lsof", f'"{shutil.which("lsof")}" "$@"\nprintf \'%s\\n\' {os.getpid()}\n')
        _stub(
            stubs,
            "ps",
            '[ "$3" = -p ] || exit 9\n'
            f'exec "{shutil.which("ps")}" "$1" "$2" -p "$(printf \'%s\' "$4" | tr \'\\n\' ,)"\n',
        )
    environment = {key: value for key, value in os.environ.items() if not key.startswith("CAO_")}
    environment.update(
        HOME=str(tmp_path / "home"),
        PATH=str(stubs) + os.pathsep + os.environ["PATH"],
        CAO_API_PORT=str(port),
    )
    try:
        result = subprocess.run(
            ["bash", "-c", block], capture_output=True, text=True, env=environment, timeout=60
        )
    finally:
        listener.kill()
        listener.wait()

    if scenario == "cao_server":
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("server answers\n")
        assert str(listener.pid) in result.stdout
    else:
        assert result.returncode == 1
        assert "server answers" not in result.stdout
        expected = {
            "not_a_cao_server_entry": "could not confirm the listener's cao-server entry point",
            "two_pids": "could not confirm one listener PID: stop and ask",
        }[scenario]
        assert expected in result.stderr
