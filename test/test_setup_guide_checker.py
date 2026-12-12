"""The agent setup guide checker rejects unsafe or stale instructions."""

from pathlib import Path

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


def test_planted_bad_guide(tmp_path: Path) -> None:
    original = make_guide(tmp_path).read_text()
    for old, new, diagnostic in [
        ("title: Install CAO\n", "", "front matter keys differ"),
        ("feature: install", "feature: wrong", "feature must match"),
        ("undo: true", "undo: maybe", "undo must"),
        ("user_steps: []", "user_steps: [1]", "user_steps must match"),
        ("## 1. Install", "## 2. Install", "numbered steps must begin at 1"),
        ("**Check:** the command succeeds.", "No verification.", "no check"),
        ("cao install code_supervisor", "cao missing-command", "unknown cao command"),
        ("cao install code_supervisor", "cao session missing-command", "unknown cao command"),
        ("cao install code_supervisor", "env | cut -d= -f1", "bare environment dump"),
        ("cao install code_supervisor", "printenv", "bare environment dump"),
        ("cao install code_supervisor", "cao env list", "cao env list"),
        ("cao install code_supervisor", "cat private-token.key", "cat of key file"),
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
