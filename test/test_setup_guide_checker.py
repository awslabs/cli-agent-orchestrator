"""The agent setup guide checker rejects unsafe or stale instructions."""

import subprocess
import sys
from pathlib import Path

import click
import pytest
from markdown_it import MarkdownIt

from scripts import check_setup_guides as checker
from scripts.check_setup_guides import check_guide


def make_guide(tmp_path: Path) -> Path:
    path = tmp_path / "install.md"
    path.write_text(
        "---\nfeature: install\ntitle: Install CAO\napplies_to: cao install\n"
        "user_steps: []\nconsent_before: []\ntouches: []\nundo: true\n---\n"
        "## 1. Install\n\n```bash\ncao install code_supervisor\n```\n\n"
        "**Check:** the command succeeds.\n\n[More](other.md)\n"
    )
    (tmp_path / "other.md").write_text("# More\n\n## Details\n")
    return path


def test_real_guides_pass() -> None:
    root = Path(__file__).resolve().parents[1]
    for name in ("install", "providers"):
        assert check_guide(root / "docs/setup" / f"{name}.md", root) == []


def test_real_guides_scan_every_fence(monkeypatch) -> None:
    root = Path(__file__).resolve().parents[1]
    counts = []
    original = checker._command_block_errors
    depth = 0

    def counted(block, path, first_line, context=None):
        nonlocal depth
        if depth == 0:
            counts.append(path)
        depth += 1
        try:
            return original(block, path, first_line, context)
        finally:
            depth -= 1

    monkeypatch.setattr(checker, "_command_block_errors", counted)
    for name in ("install", "providers"):
        path = root / "docs/setup" / f"{name}.md"
        expected = sum(
            token.type == "fence"
            and token.info.strip().split(" ")[0].lower() not in checker.OUTPUT_ONLY_INFO
            for token in MarkdownIt("commonmark").parse(path.read_text())
        )
        assert expected > 0
        counts.clear()
        check_guide(path, root)
        assert counts == [path] * expected


def test_last_step_command_block_is_checked(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    guide = tmp_path / "install.md"
    guide.write_text(
        (root / "docs/setup/install.md")
        .read_text()
        .replace("cao shutdown --session", "env\ncao shutdown --session")
    )
    assert any("bare environment dump" in error for error in check_guide(guide, root))


def test_real_install_detects_removed_click_commands(monkeypatch) -> None:
    root = Path(__file__).resolve().parents[1]
    original = click.Group.get_command
    original_root = type(checker.cli).get_command
    for group, command in (
        ("cli", "shutdown"),
        ("cli", "launch"),
        ("session", "send"),
        ("session", "status"),
    ):

        def without_command(self, context, name):
            if (self is checker.cli if group == "cli" else self.name == group) and name == command:
                return None
            return (original_root if self is checker.cli else original)(self, context, name)

        with monkeypatch.context() as patch:
            patch.setattr(click.Group, "get_command", without_command)
            patch.setattr(type(checker.cli), "get_command", without_command)
            assert any(
                "unknown cao command" in error
                for error in check_guide(root / "docs/setup/install.md", root)
            ), (group, command)


def test_real_providers_detects_removed_config_path(monkeypatch) -> None:
    root = Path(__file__).resolve().parents[1]
    original = click.Group.get_command

    def without_command(self, context, name):
        if self.name == "config" and name == "path":
            return None
        return original(self, context, name)

    with monkeypatch.context() as patch:
        patch.setattr(click.Group, "get_command", without_command)
        assert any(
            "unknown cao command config path" in error
            for error in check_guide(root / "docs/setup/providers.md", root)
        )


@pytest.mark.parametrize(
    ("commands", "unknown"),
    [
        ("cao --version\ncao frobnicate", "frobnicate"),
        ("command -v cao\nreadlink -f x", None),
        ("cao \\\n session \\\n frobnicate", "session frobnicate"),
        ("cao session \\\n status", None),
        ("command -v cao # comment \\\nreadlink -f x", None),
    ],
)
def test_click_commands_follow_logical_lines(
    tmp_path: Path, commands: str, unknown: str | None
) -> None:
    guide = make_guide(tmp_path)
    guide.write_text(guide.read_text().replace("cao install code_supervisor", commands))
    expected = [f"{guide}: unknown cao command {unknown}"] if unknown else []
    assert check_guide(guide, tmp_path) == expected


def test_planted_bad_guide(tmp_path: Path) -> None:
    original = make_guide(tmp_path).read_text()
    for old, new, diagnostic in [
        ("title: Install CAO\n", "", "front matter keys differ"),
        ("title: Install CAO", "title:", "must not be empty"),
        ("consent_before: []", "consent_before: [9]", "references absent step"),
        ("feature: install", "feature: wrong", "feature must match"),
        ("undo: true", "undo: maybe", "undo must"),
        ("user_steps: []", "user_steps: [1]", "user_steps must match"),
        ("## 1. Install", "## 2. Install", "numbered steps must begin at 1"),
        ("**Check:** the command succeeds.", "No verification.", "no check"),
        ("cao install code_supervisor", "cao missing-command", "unknown cao command"),
        ("cao install code_supervisor", "cao session missing-command", "unknown cao command"),
        ("cao install code_supervisor", "env | cut -d= -f1", "bare environment dump"),
        ("cao install code_supervisor", "printenv", "bare environment dump"),
        *[
            ("cao install code_supervisor", command, "bare environment dump")
            for command in (
                "env > /tmp/e.txt",
                "env && true",
                "  env",
                "sudo env",
                "command printenv",
                "$ env",
                "x; env",
                "echo $(env)",
                "env 2>/dev/null",
                "env &",
                "sudo -E env",
                "sudo -u root env",
                "sudo -g group env",
                "sudo -h host env",
                "sudo -p prompt env",
                "sudo -C 2 env",
                "echo `env`",
            )
        ],
        ("cao install code_supervisor", "cao env list", "cao env list"),
        ("cao install code_supervisor", "cat private-token.key", "cat of key file"),
        *[
            ("cao install code_supervisor", command, "cat of key file")
            for command in (
                "cat ~/.aws/credentials",
                "cat ~/.claude/api_key.txt",
                "cat ~/.config/gcloud/apikey.txt",
                "head secrets.json",
                "tail id_ed25519",
                "less id_rsa",
                'echo "$(cat ~/.aws/credentials)"',
                "grep . ~/.aws/credentials",
                "cat ~/.netrc",
            )
        ],
        ("[More](other.md)", "[More](absent.md)", "unresolved relative link"),
        ("[More](other.md)", "[More](other.md#absent)", "unresolved relative link or anchor"),
    ]:
        guide = tmp_path / "install.md"
        guide.write_text(original.replace(old, new))
        assert any(diagnostic in error for error in check_guide(guide, guide.parent)), diagnostic


@pytest.mark.parametrize(
    ("command", "diagnostic"),
    [
        ("cat ~/.aws/credentials \\\n | wc -l", "cat of key file"),
        ("cao env \\\nlist", "cao env list"),
        ("echo hello # comment \\\nprintenv", "bare environment dump"),
    ],
)
def test_command_blocks_check_continuations(tmp_path: Path, command: str, diagnostic: str) -> None:
    guide = make_guide(tmp_path)
    guide.write_text(guide.read_text().replace("cao install code_supervisor", command))
    assert any(diagnostic in error for error in check_guide(guide, tmp_path))


def test_command_block_reports_unparseable_line(tmp_path: Path) -> None:
    guide = make_guide(tmp_path)
    text = guide.read_text().replace(
        "cao install code_supervisor", 'echo ready\necho "unterminated'
    )
    guide.write_text(text)
    line = text.splitlines().index('echo "unterminated') + 1
    assert check_guide(guide, tmp_path) == [
        f"{guide}:{line}: cannot parse command line: No closing quotation"
    ]


def test_command_block_accepts_harmless_continuation(tmp_path: Path) -> None:
    guide = make_guide(tmp_path)
    guide.write_text(guide.read_text().replace("cao install code_supervisor", "echo \\\n hello"))
    assert check_guide(guide, tmp_path) == []


def test_public_keyboard_file_is_not_a_secret(tmp_path: Path) -> None:
    guide = make_guide(tmp_path)
    guide.write_text(
        guide.read_text().replace("cao install code_supervisor", "cat keyboard-layout.md")
    )
    assert check_guide(guide, tmp_path) == []


@pytest.mark.parametrize(
    ("name", "private"),
    [
        ("~/.grok/auth.json", True),
        ("~/.codex/auth.json", True),
        ("~/.claude/.credentials.json", True),
        ("~/.config/gh/hosts.yml", True),
        ("auth.json", True),
        ("example-auth.json", False),
        ("inventory/hosts.yml", False),
    ],
)
def test_provider_login_files(tmp_path: Path, name: str, private: bool) -> None:
    guide = make_guide(tmp_path)
    guide.write_text(guide.read_text().replace("cao install code_supervisor", f"cat {name}"))
    expected = [f"{guide}: cat of key file in command block"] if private else []
    assert check_guide(guide, tmp_path) == expected


@pytest.mark.parametrize(
    ("command", "dump"),
    [
        ("env -0", True),
        ("env --null", True),
        ("env -u NAME", True),
        ("env -0u NAME", True),
        ("env --unset NAME", True),
        ("env --unset=NAME", True),
        ("env -uNAME", True),
        ("env -0 2>/dev/null", True),
        ("env FOO=bar", True),
        ("printenv -0", True),
        ("printenv --null --", True),
        ("env FOO=bar some_command", False),
        ("env -u NAME FOO=bar some_command", False),
        ("env --unset=NAME -- some_command", False),
        ("env -uNAME some_command", False),
        ("printenv -0 NAME", False),
        ("env --help", False),
        ("printenv --version", False),
    ],
)
def test_environment_dump_options(tmp_path: Path, command: str, dump: bool) -> None:
    guide = make_guide(tmp_path)
    guide.write_text(guide.read_text().replace("cao install code_supervisor", command))
    expected = [f"{guide}: bare environment dump in command block"] if dump else []
    assert check_guide(guide, tmp_path) == expected


def test_user_step_can_omit_check(tmp_path: Path) -> None:
    guide = make_guide(tmp_path)
    guide.write_text(
        guide.read_text()
        .replace("**Check:** the command succeeds.", "> **User step.** Wait for the user.")
        .replace("user_steps: []", "user_steps: [1]")
    )
    assert check_guide(guide, guide.parent) == []


def test_fence_variants_and_inline_commands(tmp_path: Path) -> None:
    original = make_guide(tmp_path).read_text()
    guide = tmp_path / "install.md"
    for block in (
        "~~~bash\nenv\n~~~",
        "```zsh\nenv\n```",
        "- Item\n\n  ```bash\n  env\n  ```",
        "> ```bash\n> env\n> ```",
    ):
        guide.write_text(original.replace("**Check:**", block + "\n\n**Check:**"))
        assert any("bare environment dump" in error for error in check_guide(guide, tmp_path))
    guide.write_text(original + "\nThen run `cao session frobnicate`.\n")
    assert any("unknown cao command" in error for error in check_guide(guide, tmp_path))
    guide.write_text(original + "\nNever run `cao env list`.\n")
    assert check_guide(guide, tmp_path) == []


def test_invalid_last_step_and_fenced_check(tmp_path: Path) -> None:
    original = make_guide(tmp_path).read_text()
    guide = tmp_path / "install.md"
    for heading in ("## 2) B", "### 2. B", "# 2. B"):
        guide.write_text(original + "\n" + heading + "\nNo check.\n")
        errors = check_guide(guide, tmp_path)
        assert any("step heading must use ## N." in error for error in errors)
        assert any("has no check" in error for error in errors)
    guide.write_text(
        original.replace(
            "**Check:** the command succeeds.", "```text\n**Check:** the command succeeds.\n```"
        )
    )
    assert any("no check" in error for error in check_guide(guide, tmp_path))


def test_main_checks_selected_root(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    assert checker.main(root) == 0
    setup = tmp_path / "docs/setup"
    setup.mkdir(parents=True)
    make_guide(setup).write_text("---\nfeature: install\n---\n## 1. A\nNo check.\n")
    assert checker.main(tmp_path) == 1


def test_script_exit_status_checks_selected_root(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    setup = tmp_path / "docs/setup"
    setup.mkdir(parents=True)
    make_guide(setup).write_text("---\nfeature: install\n---\n## 1. A\nNo check.\n")
    script = root / "scripts/check_setup_guides.py"
    for selected_root, expected in ((tmp_path, 1), (root, 0)):
        result = subprocess.run(
            [sys.executable, str(script), str(selected_root)],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == expected, result.stderr


@pytest.mark.parametrize("scenario", ["empty", "missing", "wrong-root", "support-files-only"])
def test_script_fails_if_no_guides_are_found(tmp_path: Path, scenario: str) -> None:
    root = Path(__file__).resolve().parents[1]
    setup = tmp_path / "docs/setup"
    if scenario != "missing":
        setup.mkdir(parents=True)
    if scenario == "support-files-only":
        for name in ("README.md", "TEMPLATE.md", "snippets.md"):
            (setup / name).touch()
    selected_root = root / "docs/setup" if scenario == "wrong-root" else tmp_path
    result = subprocess.run(
        [sys.executable, str(root / "scripts/check_setup_guides.py"), str(selected_root)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert f"{selected_root / 'docs/setup'}: no setup guide files found" in result.stderr


def test_make_recipe_does_not_ignore_guide_failures() -> None:
    root = Path(__file__).resolve().parents[1]
    makefile = (root / "Makefile").read_text(encoding="utf-8")
    assert "\ncheck-setup-guides:\n\tuv run python scripts/check_setup_guides.py\n" in makefile
