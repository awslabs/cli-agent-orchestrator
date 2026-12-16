"""Keep the shipped band list in sync with its documentation and built-in profiles."""

from pathlib import Path

from cli_agent_orchestrator.services.ephemeral_service import BAND_NAMES
from cli_agent_orchestrator.utils.ephemeral_names import routes_to_ephemeral_store

ROOT = Path(__file__).resolve().parents[2]


def test_band_names_match_included_table():
    document = (ROOT / "docs/issues/801-ephemeral-agents/band-names.md").read_text()
    included = document.split("## Included (94 names)\n", 1)[1].split("\n## Excluded", 1)[0]
    rows = [
        line.split("|")
        for line in included.splitlines()
        if line.startswith("| ") and line.split("|", 2)[1].strip().isdigit()
    ]
    assert [int(row[1].strip()) for row in rows] == list(range(1, 95))
    names = [row[2].strip() for row in rows]
    assert len(names) == 94
    assert names == list(BAND_NAMES)


def test_built_in_profiles_do_not_clash_with_ephemeral_names():
    band_names = {name.casefold() for name in BAND_NAMES}
    profiles = ROOT / "src/cli_agent_orchestrator/agent_store"
    names = [profile.stem for profile in profiles.glob("*.md")]
    assert names
    assert "developer" in names
    for name in names:
        assert not routes_to_ephemeral_store(name), name
        assert name.casefold() not in band_names, name
