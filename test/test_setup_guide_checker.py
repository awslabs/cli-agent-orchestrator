"""The agent setup guide checker rejects unsafe or stale instructions."""

from pathlib import Path

import click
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
    original = checker._fences
    counts = []

    def counted(tokens):
        fences = original(tokens)
        counts.append(len(fences))
        return fences

    monkeypatch.setattr(checker, "_fences", counted)
    for name in ("install", "providers"):
        path = root / "docs/setup" / f"{name}.md"
        expected = sum(
            token.type == "fence" for token in MarkdownIt("commonmark").parse(path.read_text())
        )
        check_guide(path, root)
        assert counts[-1] == expected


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
        ("config", "path"),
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
            )
        ],
        ("cao install code_supervisor", "cao env list", "cao env list"),
        ("cao install code_supervisor", "cat private-token.key", "cat of key file"),
        *[
            ("cao install code_supervisor", command, "cat of key file")
            for command in (
                "cat ~/.aws/credentials",
                "cat ~/.claude/api_key.txt",
                "head secrets.json",
                "tail id_ed25519",
                "less id_rsa",
            )
        ],
        ("[More](other.md)", "[More](absent.md)", "unresolved relative link"),
        ("[More](other.md)", "[More](other.md#absent)", "unresolved relative link or anchor"),
    ]:
        guide = tmp_path / "install.md"
        guide.write_text(original.replace(old, new))
        assert any(diagnostic in error for error in check_guide(guide, guide.parent)), diagnostic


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
    for block in ("~~~bash\nenv\n~~~", "```zsh\nenv\n```", "- Item\n\n  ```bash\n  env\n  ```"):
        guide.write_text(original.replace("**Check:**", block + "\n\n**Check:**"))
        assert any("bare environment dump" in error for error in check_guide(guide, tmp_path))
    guide.write_text(original + "\nThen run `cao session frobnicate`.\n")
    assert any("unknown cao command" in error for error in check_guide(guide, tmp_path))
    guide.write_text(original + "\nNever run `cao env list`.\n")
    assert check_guide(guide, tmp_path) == []


def test_invalid_last_step_and_fenced_check(tmp_path: Path) -> None:
    original = make_guide(tmp_path).read_text()
    guide = tmp_path / "install.md"
    for heading in ("## 2) B", "### 2. B"):
        guide.write_text(original + "\n" + heading + "\nNo check.\n")
        assert check_guide(guide, tmp_path)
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
