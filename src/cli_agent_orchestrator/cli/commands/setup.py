"""Read packaged agent-led setup guides without running their commands."""

import re
from importlib import resources
from pathlib import Path

import click

SHARED_PAGES = frozenset({"snippets"})


def _guides():
    shipped = resources.files("cli_agent_orchestrator").joinpath("setup_guides")
    if shipped.is_dir():
        return shipped
    source = Path(__file__).resolve().parents[4] / "docs" / "setup"
    if source.is_dir():
        return source
    raise click.ClickException("Setup guides are missing from this CAO installation")


def _metadata(text: str) -> dict[str, str]:
    match = re.match(r"\A---\n(.*?)\n---\n", text, re.DOTALL)
    if match is None:
        return {}
    return dict(re.findall(r"^([a-z_]+):\s*(.*?)\s*$", match.group(1), re.MULTILINE))


@click.group()
def setup():
    """Browse agent-led setup guides."""


@setup.command("list")
def list_guides():
    """List setup features, titles, and their status."""
    guides = _guides()
    index = guides.joinpath("README.md").read_text(encoding="utf-8")
    status = dict(
        re.findall(
            r"^\| \[[^]]+\]\([^)]+\) \| `([^`]+)` \|[^\n]*?\| (.*?) \|$", index, re.MULTILINE
        )
    )
    click.echo("FEATURE\tTITLE\tSTATUS")
    skipped = {"README.md", "TEMPLATE.md"} | {f"{page}.md" for page in SHARED_PAGES}
    for guide in sorted(guides.iterdir(), key=lambda path: path.name):
        if guide.name in skipped or not guide.name.endswith(".md"):
            continue
        metadata = _metadata(guide.read_text(encoding="utf-8"))
        if not metadata.get("feature") or not metadata.get("title"):
            raise click.ClickException(f"Invalid setup guide metadata: {guide.name}")
        click.echo(
            f"{metadata['feature']}\t{metadata['title']}\t{status.get(metadata['feature'], 'Available')}"
        )


@setup.command("show")
@click.argument("feature")
def show_guide(feature: str):
    """Print a shipped setup guide by feature ID; do not execute it."""
    if not re.fullmatch(r"[a-z][a-z0-9-]*", feature):
        raise click.ClickException(f"Unknown setup feature: {feature}")
    guide = _guides().joinpath(f"{feature}.md")
    if not guide.is_file() or (
        feature not in SHARED_PAGES
        and _metadata(guide.read_text(encoding="utf-8")).get("feature") != feature
    ):
        raise click.ClickException(f"Unknown setup feature: {feature}")
    click.echo(guide.read_text(encoding="utf-8"), nl=False)
