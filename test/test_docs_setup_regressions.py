"""Guards for instructions that can mislead a first CAO installation."""

import os
import re
import subprocess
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
    before_backup = backup.split('CAO_HOME="$(dirname "$(cao config path)")"', 1)[0]
    assert "CAO_AGENTS_DIR" in before_backup
    assert "KIRO_HOME" in before_backup
    assert "ENVIRON" in before_backup
    assert 'if [ -n "$SET_KIRO_DIR_NAMES" ]; then' in before_backup
    assert "stop and ask" in before_backup.split("ENVIRON", 1)[1]
    assert "exit 1" in before_backup.split("ENVIRON", 1)[1]


def test_option_a_keeps_provider_check_operator_local() -> None:
    guide = (SETUP / "install.md").read_text()
    option_a = guide.split("**A. In a terminal", 1)[1].split("**B. In the background", 1)[0]
    server_check = guide.split("## 7. Check", 1)[1].split("## 8.", 1)[0].partition("\n")[2]
    assert "$PATH" not in option_a
    assert "${PATH}" not in option_a
    normalized_check = " ".join(server_check.split())
    assert "use the `command -v` result" not in normalized_check
    assert "use the `PATH` value the user recorded" not in normalized_check
    expected = """
Follow [Find the server's Python](snippets.md#find-the-servers-python). Have the operator
keep any process arguments local and compare the interpreter with this install.

**What you should see:** the import succeeds, the last line prints the same path twice,
and that path is step 4's path. Then the `cao` you'll type, and the server it talks to, are
the same install.

Now check the server's `PATH` finds the provider. For Claude Code the server answers that
itself:

```bash
curl -sf "http://127.0.0.1:${CAO_API_PORT:-9889}/health" | python3 -c 'import json, sys; print("claude:", json.load(sys.stdin)["components"]["claude"])'
```

**What you should see**, for `claude_code`: `claude: ok`. For the other providers, follow the
provider guide's [server and pane `PATH` check](providers.md#4-check-the-server-and-the-pane-find-the-same-cli),
with the operator running it locally in the server's launch environment and working
directory. For option B, use the context that started the background process. For option A,
the user runs the comparison from the terminal setup they used in step 6. Ask only for
agreement or the verified absolute executable paths and versions.

- `claude: unavailable` while `command -v claude` works in your shell: the server was
  started with another `PATH`. A launch would wait about two minutes and then fail with
  `cao-server refused the launch (500): Failed to create session: Claude Code initialization timed out after 60s`.
  With the user's OK, stop the server (only if you started it: option B's pid), start it
  again from a shell where the CLI resolves, and rerun the checks in step 6 and this step.
"""
    assert normalized_check == " ".join(expected.split())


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
