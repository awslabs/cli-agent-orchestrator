"""An exact read opens the vault note whose key it was given (#1974)."""

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import (
    Base,
    MemoryRelationshipModel,
    MemoryUsageNoteModel,
    VaultNoteModel,
)
from cli_agent_orchestrator.services import (
    memory_briefing,
    memory_relationship_service,
    memory_service,
    settings_service,
)
from cli_agent_orchestrator.services.memory_service import (
    MemoryAmbiguousScopeError,
    MemoryNotFoundError,
    MemoryService,
    resolve_project_id,
)
from cli_agent_orchestrator.services.vault import reader, reconcile
from cli_agent_orchestrator.services.vault.config import FolderMapping, VaultConfig, VaultSpec

LONG_NAME = "Why the brass valve must be turned before the iron one is opened"


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'state.db'}")
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def vault_edges(engine):
    """Read the stored relationship rows as (source, target, status)."""

    def read() -> set[tuple[str, str, str]]:
        with sessionmaker(bind=engine)() as db:
            rows = db.query(MemoryRelationshipModel).all()
            return {(row.source_key, row.target_key, row.status) for row in rows}

    return read


@pytest.fixture
def open_vault(tmp_path, monkeypatch, engine):
    """Index real vault notes and return the service that reads them.

    A second call replaces the notes, so one that is left out is deleted.
    """

    def build(notes: dict[str, str], project_notes: dict[str, str] | None = None) -> MemoryService:
        for name, texts in (("Notes", notes), ("Project", project_notes or {})):
            folder = tmp_path / "vault" / name
            folder.mkdir(parents=True, exist_ok=True)
            for old in folder.glob("*.md"):
                old.unlink()
            for title, text in texts.items():
                (folder / f"{title}.md").write_text(text, encoding="utf-8")
        vault = VaultSpec(
            id="exact-key",
            root=str(tmp_path / "vault"),
            managed_folder="CAO",
            mappings=[
                FolderMapping(folder="Notes", scope="global", inject=True),
                FolderMapping(
                    folder="Project", scope="project", scope_id=resolve_project_id(tmp_path)
                ),
                FolderMapping(folder="CAO", scope="agent", scope_id="writer", writable=True),
            ],
        )
        session = sessionmaker(bind=engine)
        monkeypatch.setattr(reconcile, "SessionLocal", session)
        monkeypatch.setattr(reader, "SessionLocal", session)
        monkeypatch.setattr(memory_service, "_is_memory_enabled", lambda: True)
        config = VaultConfig(enabled=True, vaults=[vault])
        monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)
        reconcile.reconcile(vault, apply=True, run_id="exact-key")
        return MemoryService(base_dir=tmp_path / "native", db_engine=engine)

    return build


@pytest.mark.asyncio
async def test_a_double_hyphen_key_does_not_stop_the_reconcile(open_vault):
    service = open_vault({LONG_NAME: "Brass valve first.", "Other": "Iron valve second."})

    recalled = await service.recall(query="valve", scope="global")

    assert {note.content for note in recalled} == {"Brass valve first.", "Iron valve second."}


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["global", None])
async def test_a_recalled_key_with_a_double_hyphen_opens_its_note(open_vault, scope):
    service = open_vault({LONG_NAME: "Brass valve first."})
    (recalled,) = await service.recall(query="brass valve", scope="global")
    assert "--" in recalled.key  # the name is cut right after a hyphen

    note = await service.get_memory(recalled.key, scope=scope)

    assert (note["key"], note["content"]) == (recalled.key, "Brass valve first.")


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["global", None])
async def test_two_keys_that_differ_only_in_hyphens_open_their_own_note(open_vault, scope):
    service = open_vault(
        {
            "Double": "---\ncao: {key: my--key}\n---\nDouble hyphen.",
            "Single": "---\ncao: {key: my-key}\n---\nSingle hyphen.",
        }
    )

    assert "Double hyphen." in (await service.get_memory("my--key", scope=scope))["content"]
    assert "Single hyphen." in (await service.get_memory("my-key", scope=scope))["content"]


@pytest.mark.asyncio
async def test_a_loosely_typed_key_still_opens_the_note(open_vault):
    """Pins existing behavior."""
    service = open_vault({"Single": "---\ncao: {key: my-key}\n---\nSingle hyphen."})

    for typed in ("My-Key", "my--key"):
        assert (await service.get_memory(typed, scope="global"))["key"] == "my-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["../Notes/Single", "../../native/x", "/etc/passwd"])
async def test_a_key_shaped_like_a_path_opens_nothing(open_vault, key):
    """Pins existing behavior."""
    service = open_vault({"Single": "---\ncao: {key: my-key}\n---\nSingle hyphen."})

    with pytest.raises(MemoryNotFoundError):
        await service.get_memory(key, scope="global")


DOUBLE = "---\ncao: {key: my--key}\n---\nDouble hyphen."
SINGLE = "---\ncao: {key: my-key}\n---\nSingle hyphen."


def test_links_from_and_to_a_double_hyphen_key_are_stored_under_that_key(open_vault, vault_edges):
    open_vault(
        {"Double": f"{DOUBLE} [[Other]]", "Other": "---\ncao: {key: other}\n---\nSee [[Double]]."}
    )

    assert vault_edges() == {("my--key", "other", "active"), ("other", "my--key", "active")}


def test_deleting_a_double_hyphen_note_removes_its_links_and_no_others(
    open_vault, vault_edges, engine
):
    others = {"Single": f"{SINGLE} [[Other]]", "Other": "---\ncao: {key: other}\n---\nPlain."}
    open_vault({"Double": f"{DOUBLE} [[Other]]", **others})
    assert vault_edges() == {("my--key", "other", "active"), ("my-key", "other", "active")}
    with sessionmaker(bind=engine)() as db:
        # A rejection is only kept while its row is, so a wrong purge would lose it.
        db.query(MemoryRelationshipModel).filter_by(source_key="my-key").one().status = "rejected"
        db.commit()

    open_vault(others)

    assert vault_edges() == {("my-key", "other", "rejected")}


@pytest.mark.asyncio
async def test_a_key_stored_as_given_wins_over_its_sanitised_form_in_another_scope(
    open_vault, tmp_path
):
    service = open_vault({"Double": DOUBLE}, project_notes={"Single": SINGLE})
    context = {"cwd": str(tmp_path)}

    for key, scope in (("my--key", "global"), ("my-key", "project")):
        note = await service.get_memory(key, terminal_context=context)
        assert (note["key"], note["scope"]) == (key, scope)


@pytest.mark.asyncio
async def test_an_ambiguous_scope_names_the_key_that_matched(open_vault, tmp_path):
    service = open_vault({"Double": DOUBLE}, project_notes={"Double": DOUBLE})

    with pytest.raises(MemoryAmbiguousScopeError) as caught:
        await service.get_memory("my--key", terminal_context={"cwd": str(tmp_path)})

    assert caught.value.key == "my--key"


@pytest.fixture
def excluded_keys(engine):
    """Read the keys of the notes that were forgotten."""

    def read() -> set[str]:
        with sessionmaker(bind=engine)() as db:
            return {row.cao_key for row in db.query(VaultNoteModel).filter_by(status="excluded")}

    return read


@pytest.mark.asyncio
async def test_forgetting_a_double_hyphen_note_leaves_the_other_note_alone(
    open_vault, vault_edges, excluded_keys, engine, monkeypatch
):
    service = open_vault(
        {
            "Double": f"{DOUBLE} [[Other]]",
            "Single": f"{SINGLE} [[Other]]",
            "Other": "---\ncao: {key: other}\n---\nPlain.",
        }
    )
    monkeypatch.setattr(memory_relationship_service, "SessionLocal", sessionmaker(bind=engine))
    with sessionmaker(bind=engine)() as db:
        # The clean-up of a native copy removes every link that is not the vault's.
        db.query(MemoryRelationshipModel).filter_by(source_key="my-key").one().origin = "human"
        db.commit()

    for _ in range(2):  # forgetting it again must not move on to the other note
        result = await service.forget("my--key", scope="global")

        assert (result.action, result.path) == ("deindexed", "Notes/Double.md")
        assert excluded_keys() == {"my--key"}
        assert vault_edges() == {("my-key", "other", "active")}


@pytest.mark.asyncio
async def test_forget_does_not_move_on_to_a_note_with_a_similar_key(open_vault, excluded_keys):
    service = open_vault({"Single": SINGLE})

    result = await service.forget("my--key", scope="global")

    assert result.action == "absent"
    assert excluded_keys() == set()


@pytest.mark.asyncio
async def test_forget_sanitises_a_key_no_vault_note_can_have(open_vault, excluded_keys):
    """Pins existing behavior."""
    service = open_vault({"Single": SINGLE})

    result = await service.forget("My-Key", scope="global")

    assert (result.action, result.path) == ("deindexed", "Notes/Single.md")
    assert excluded_keys() == {"my-key"}


@pytest.mark.asyncio
async def test_forgetting_a_key_no_note_has_reports_it_absent(open_vault, excluded_keys):
    service = open_vault({"Other": "---\ncao: {key: other}\n---\nPlain."})

    result = await service.forget("my--key", scope="global")

    assert result.action == "absent"
    assert excluded_keys() == set()


@pytest.mark.asyncio
async def test_related_walks_from_the_note_stored_under_the_given_key(open_vault, tmp_path):
    first, second = ("---\ncao: {key: %s}\n---\nPlain." % key for key in ("first", "second"))
    service = open_vault(
        {
            "Double": f"{DOUBLE} [[First]]",
            "Single": f"{SINGLE} [[Second]]",
            "First": first,
            "Second": second,
        }
    )

    for scope in ("global", None):
        for key, neighbour in (("my--key", "first"), ("my-key", "second")):
            result = await service.related(
                key, scope=scope, terminal_context={"cwd": str(tmp_path)}
            )
            assert (result["key"], [item["key"] for item in result["neighbours"]]) == (
                key,
                [neighbour],
            )


@pytest.mark.asyncio
async def test_related_falls_back_to_the_sanitised_key(open_vault):
    """Pins existing behavior."""
    service = open_vault(
        {"Single": f"{SINGLE} [[Other]]", "Other": "---\ncao: {key: other}\n---\nPlain."}
    )

    result = await service.related("My--Key", scope="global")

    assert (result["key"], [item["key"] for item in result["neighbours"]]) == ("my-key", ["other"])


@pytest.mark.asyncio
async def test_forgetting_an_absent_key_blanks_only_its_own_receipts(open_vault, engine):
    service = open_vault({"Other": "---\ncao: {key: other}\n---\nPlain."})
    with sessionmaker(bind=engine)() as db:
        for position, key in enumerate(("my--key", "my-key", "other")):
            db.add(
                MemoryUsageNoteModel(
                    event_id=1, position=position, key=key, scope="global", source_kind="vault"
                )
            )
        db.commit()

    result = await service.forget("my--key", scope="global")

    assert result.action == "absent"
    with sessionmaker(bind=engine)() as db:
        notes = db.query(MemoryUsageNoteModel).order_by(MemoryUsageNoteModel.position)
        assert [note.key for note in notes] == ["", "my-key", "other"]


@pytest.mark.parametrize("origins", [("vault",), ["vault"], ("vault", "human")])
def test_a_vault_purge_matches_the_stored_key_whatever_origins_it_selects(
    open_vault, vault_edges, engine, origins
):
    other = "---\ncao: {key: other}\n---\nPlain."
    open_vault({"Double": f"{DOUBLE} [[Other]]", "Single": f"{SINGLE} [[Other]]", "Other": other})
    service = memory_relationship_service.MemoryRelationshipService(sessionmaker(bind=engine))

    removed = service.purge_for_key("global", None, "my--key", origins=origins, source_kind="vault")

    assert removed == 1
    assert vault_edges() == {("my-key", "other", "active")}


@pytest.fixture
def linked_notes(open_vault, engine, monkeypatch):
    """Index two notes whose keys differ only in hyphens, each with its own link."""
    monkeypatch.setattr(memory_relationship_service, "SessionLocal", sessionmaker(bind=engine))
    open_vault(
        {
            "Double": f"{DOUBLE} [[First]]",
            "Single": f"{SINGLE} [[Second]]",
            "First": "---\ncao: {key: first}\n---\nPlain.",
            "Second": "---\ncao: {key: second}\n---\nPlain.",
        }
    )
    return memory_relationship_service.MemoryRelationshipService()


def test_listing_links_reads_the_source_under_its_stored_key(linked_notes):
    def targets(**kwargs) -> list[str]:
        return [row.target_key for row in linked_notes.list_relationships("global", **kwargs)]

    assert targets(source_key="my--key") == ["first"]
    assert targets(source_key="my-key") == ["second"]
    assert targets(source_key="My-Key") == ["second"]
    assert targets(source_keys=["my--key"]) == ["first"]
    assert sorted(targets(source_keys=["my--key", "my-key", "..."])) == ["first", "second"]


def test_listing_links_falls_back_to_the_sanitised_source(open_vault, linked_notes):
    """Pins existing behavior."""
    open_vault({"Single": f"{SINGLE} [[Second]]", "Second": "---\ncao: {key: second}\n---\nPlain."})

    (row,) = linked_notes.list_relationships("global", source_key="my--key")

    assert (row.source_key, row.target_key) == ("my-key", "second")


def test_batched_link_reads_use_the_stored_key(linked_notes, engine):
    keys = ["my--key", "my-key"]
    with sessionmaker(bind=engine)() as db:
        types = {type_ for (type_,) in db.query(MemoryRelationshipModel.type)}
        assert len(types) == 1
        (type_,) = types
    assert linked_notes.active_targets_for("global", None, keys, type_) == {
        "my--key": ["first"],
        "my-key": ["second"],
    }
    assert linked_notes.active_targets("global", None, "my--key", type_) == ["first"]

    with sessionmaker(bind=engine)() as db:
        row = db.query(MemoryRelationshipModel).filter_by(source_key="my--key").one()
        row.type, row.source_key, row.target_key = "supersedes", "first", "my--key"
        db.commit()
    assert linked_notes.superseded_targets("global", None, keys) == {"my--key"}
    assert linked_notes.is_superseded("global", None, "my--key")
    assert not linked_notes.is_superseded("global", None, "my-key")


def test_changing_a_notes_key_in_place_leaves_the_other_notes_links(open_vault, vault_edges):
    others = {"Single": f"{SINGLE} [[Other]]", "Other": "---\ncao: {key: other}\n---\nPlain."}
    open_vault({"Double": f"{DOUBLE} [[Other]]", **others})
    assert vault_edges() == {("my--key", "other", "active"), ("my-key", "other", "active")}

    open_vault({"Double": "---\ncao: {key: renamed}\n---\nNo link now.", **others})

    assert vault_edges() == {("my-key", "other", "active")}


@pytest.mark.asyncio
async def test_related_names_the_key_that_matched_in_several_scopes(open_vault, tmp_path):
    service = open_vault({"Double": DOUBLE}, project_notes={"Double": DOUBLE})

    result = await service.related("my--key", terminal_context={"cwd": str(tmp_path)})

    assert result["error_kind"] == "ambiguous_scope"
    assert result["error"].endswith(": my--key")


def test_contradictions_are_read_under_the_stored_key(linked_notes, engine):
    with sessionmaker(bind=engine)() as db:
        row = db.query(MemoryRelationshipModel).filter_by(source_key="my--key").one()
        row.type = "contradiction"
        db.commit()

    (found,) = linked_notes.contradictions_for("global", None, "my--key")

    assert (found.source_key, found.target_key) == ("my--key", "first")
    assert linked_notes.contradictions_for("global", None, "my-key") == []


def test_a_worker_briefing_opens_the_note_under_the_given_key(open_vault, engine, monkeypatch):
    service = open_vault({"Double": DOUBLE, "Single": SINGLE})
    monkeypatch.setattr(service, "_get_terminal_context", lambda _id: {"provider": "codex"})
    monkeypatch.setattr(memory_service, "MemoryService", lambda: service)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))

    _, record = asyncio.run(memory_briefing.prepare_briefing("worker", {"keys": ["my--key"]}))

    assert record["briefed"] == [{"key": "my--key", "scope": "global"}]
