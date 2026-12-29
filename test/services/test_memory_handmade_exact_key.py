"""memory_get opens a hand-made note file under the file name recall lists (#1974)."""

import asyncio

import pytest

from cli_agent_orchestrator.services.memory_service import MemoryNotFoundError, MemoryService


@pytest.fixture
def notes(tmp_path):
    """Store oldnote and my-key, then copy them by hand to other file names."""
    svc = MemoryService(base_dir=tmp_path)
    asyncio.run(
        svc.store(content="oldnote text", scope="global", memory_type="project", key="oldnote")
    )
    asyncio.run(
        svc.store(content="my-key text", scope="global", memory_type="project", key="my-key")
    )
    topic_dir = tmp_path / "global" / "wiki" / "global"
    source = (topic_dir / "oldnote.md").read_text(encoding="utf-8")
    for name, text in (
        ("Old_Note.md", "Old note hand text"),
        ("Lone_Note.md", "Lone note hand text"),
        ("my--key.md", "my double dash text"),
    ):
        (topic_dir / name).write_text(source.replace("oldnote text", text), encoding="utf-8")
    return svc


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("Old_Note", "Old note hand text"),
        ("my--key", "my double dash text"),
        ("Lone_Note", "Lone note hand text"),
    ],
)
def test_memory_get_opens_the_hand_made_note_named_by_the_key(notes, key, expected):
    result = asyncio.run(notes.get_memory(key, scope="global"))
    assert result["key"] == key
    assert expected in result["content"]


@pytest.mark.parametrize(
    ("key", "expected"), [("oldnote", "oldnote text"), ("my-key", "my-key text")]
)
def test_memory_get_still_opens_the_stored_note_under_its_own_key(notes, key, expected):
    result = asyncio.run(notes.get_memory(key, scope="global"))
    assert result["key"] == key
    assert expected in result["content"]


def test_memory_get_falls_back_to_the_sanitised_key_when_no_hand_made_note_matches(notes):
    result = asyncio.run(notes.get_memory("Old Note", scope="global"))
    assert result["key"] == "oldnote"


def test_memory_get_does_not_open_a_hand_made_note_through_a_path(notes):
    try:
        result = asyncio.run(notes.get_memory("../global/Old_Note", scope="global"))
    except MemoryNotFoundError:
        return
    assert result["key"] != "Old_Note"
    assert "Old note hand text" not in result["content"]


def _topic_dir(svc):
    return svc.base_dir / "global" / "wiki" / "global"


def test_memory_forget_deletes_the_hand_made_note_when_the_sanitised_note_also_exists(notes):
    topic_dir = _topic_dir(notes)
    result = asyncio.run(notes.forget("Old_Note", scope="global"))
    assert result.action == "deleted"
    assert not (topic_dir / "Old_Note.md").exists()
    assert (topic_dir / "oldnote.md").exists()
    assert "oldnote text" in asyncio.run(notes.get_memory("oldnote", scope="global"))["content"]


def test_memory_forget_deletes_the_hand_made_note_when_it_is_alone(notes):
    topic_dir = _topic_dir(notes)
    (topic_dir / "oldnote.md").unlink()
    result = asyncio.run(notes.forget("Old_Note", scope="global"))
    assert result.action == "deleted"
    assert not (topic_dir / "Old_Note.md").exists()
    assert (topic_dir / "Lone_Note.md").exists()


def test_memory_forget_deletes_a_lone_hand_made_note_with_no_sanitised_sibling(tmp_path):
    svc = MemoryService(base_dir=tmp_path)
    asyncio.run(svc.store(content="seed text", scope="global", memory_type="project", key="seed"))
    topic_dir = _topic_dir(svc)
    source = (topic_dir / "seed.md").read_text(encoding="utf-8")
    (topic_dir / "seed.md").unlink()
    (topic_dir / "Lone_Note.md").write_text(
        source.replace("seed text", "Lone note hand text"), encoding="utf-8"
    )
    assert asyncio.run(svc.get_memory("Lone_Note", scope="global"))["key"] == "Lone_Note"
    result = asyncio.run(svc.forget("Lone_Note", scope="global"))
    assert result.action == "deleted"
    assert not (topic_dir / "Lone_Note.md").exists()


def test_memory_forget_still_deletes_the_stored_note_under_its_own_key(notes):
    topic_dir = _topic_dir(notes)
    result = asyncio.run(notes.forget("oldnote", scope="global"))
    assert result.action == "deleted"
    assert not (topic_dir / "oldnote.md").exists()
    assert (topic_dir / "Old_Note.md").exists()


def test_memory_forget_falls_back_to_the_sanitised_key_when_no_hand_made_note_matches(notes):
    topic_dir = _topic_dir(notes)
    result = asyncio.run(notes.forget("Old Note", scope="global"))
    assert result.action == "deleted"
    assert not (topic_dir / "oldnote.md").exists()
    assert (topic_dir / "Old_Note.md").exists()


def test_memory_forget_does_not_delete_a_hand_made_note_through_a_path(notes):
    topic_dir = _topic_dir(notes)
    try:
        asyncio.run(notes.forget("../global/Old_Note", scope="global"))
    except ValueError:
        pass
    assert (topic_dir / "Old_Note.md").exists()


def _relationship_rows(session_factory):
    from cli_agent_orchestrator.clients.database import MemoryRelationshipModel

    with session_factory() as db:
        return {(r.source_key, r.target_key) for r in db.query(MemoryRelationshipModel).all()}


def _relationship_db(monkeypatch, tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from cli_agent_orchestrator.clients import database
    from cli_agent_orchestrator.clients.database import Base, MemoryRelationshipModel
    from cli_agent_orchestrator.services import memory_relationship_service

    engine = create_engine(f"sqlite:///{tmp_path / 'relationships.db'}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", session_factory)
    monkeypatch.setattr(memory_relationship_service, "SessionLocal", session_factory)
    with session_factory() as db:
        db.add_all(
            [
                MemoryRelationshipModel(
                    scope="global",
                    scope_id="",
                    source_key="oldnote",
                    target_key="other",
                    type="related",
                    origin="human",
                    status="active",
                ),
                MemoryRelationshipModel(
                    scope="global",
                    scope_id="",
                    source_key="my--key",
                    target_key="other",
                    type="related",
                    origin="human",
                    status="active",
                ),
            ]
        )
        db.commit()
    return session_factory


def test_memory_forget_of_a_hand_made_note_keeps_the_sanitised_note_links(
    notes, tmp_path, monkeypatch
):
    session_factory = _relationship_db(monkeypatch, tmp_path)
    topic_dir = _topic_dir(notes)
    result = asyncio.run(notes.forget("Old_Note", scope="global"))
    assert result.action == "deleted"
    assert not (topic_dir / "Old_Note.md").exists()
    assert (topic_dir / "oldnote.md").exists()
    assert _relationship_rows(session_factory) == {("oldnote", "other"), ("my--key", "other")}


def test_memory_forget_still_purges_the_links_of_an_exact_double_hyphen_note(
    notes, tmp_path, monkeypatch
):
    session_factory = _relationship_db(monkeypatch, tmp_path)
    result = asyncio.run(notes.forget("my--key", scope="global"))
    assert result.action == "deleted"
    assert _relationship_rows(session_factory) == {("oldnote", "other")}


def test_memory_forget_of_a_hand_made_note_ignores_a_ruling_on_the_sanitised_key(
    notes, monkeypatch
):
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "get_approved_note_rulings", lambda: ["oldnote"])
    topic_dir = _topic_dir(notes)
    result = asyncio.run(notes.forget("Old_Note", scope="global"))
    assert result.action == "deleted"
    assert not (topic_dir / "Old_Note.md").exists()
    assert (topic_dir / "oldnote.md").exists()
    with pytest.raises(ValueError, match="oldnote is an approved standing rule"):
        asyncio.run(notes.forget("oldnote", scope="global"))
    with pytest.raises(ValueError, match="oldnote is an approved standing rule"):
        asyncio.run(notes.forget("Old Note", scope="global"))


def test_memory_forget_refuses_a_hand_made_note_that_is_itself_an_approved_ruling(
    notes, monkeypatch
):
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "get_approved_note_rulings", lambda: ["Old_Note"])
    with pytest.raises(ValueError, match="Old_Note is an approved standing rule"):
        asyncio.run(notes.forget("Old_Note", scope="global"))
    assert (_topic_dir(notes) / "Old_Note.md").exists()


def _hand_copy(note_dir, source_name, target_name, old_text, new_text):
    source = (note_dir / source_name).read_text(encoding="utf-8")
    (note_dir / target_name).write_text(source.replace(old_text, new_text), encoding="utf-8")


def test_session_hand_made_note_is_seen_only_from_its_own_session(tmp_path):
    svc = MemoryService(base_dir=tmp_path)
    own = {"session_name": "s1"}
    asyncio.run(
        svc.store(
            content="s1 text",
            scope="session",
            memory_type="reference",
            key="oldnote",
            terminal_context=own,
        )
    )
    session_dir = tmp_path / "global" / "wiki" / "session" / "s1"
    _hand_copy(session_dir, "oldnote.md", "Old_Note.md", "s1 text", "hand s1")

    result = asyncio.run(svc.get_memory("Old_Note", scope="session", terminal_context=own))
    assert result["key"] == "Old_Note"
    assert "hand s1" in result["content"]
    with pytest.raises(MemoryNotFoundError):
        asyncio.run(
            svc.get_memory("Old_Note", scope="session", terminal_context={"session_name": "s2"})
        )
    asyncio.run(svc.forget("Old_Note", scope="session", terminal_context={"session_name": "s2"}))
    assert (session_dir / "Old_Note.md").exists()

    result = asyncio.run(svc.forget("Old_Note", scope="session", terminal_context=own))
    assert result.action == "deleted"
    assert not (session_dir / "Old_Note.md").exists()
    assert (session_dir / "oldnote.md").exists()


def test_agent_hand_made_note_is_seen_only_from_its_own_agent(tmp_path):
    svc = MemoryService(base_dir=tmp_path)
    asyncio.run(
        svc.store(
            content="agent text",
            scope="agent",
            memory_type="reference",
            key="oldnote",
            terminal_context={"agent_profile": "writer"},
        )
    )
    agent_dir = tmp_path / "global" / "wiki" / "agent" / "writer"
    _hand_copy(agent_dir, "oldnote.md", "Old_Note.md", "agent text", "hand agent")

    result = asyncio.run(
        svc.get_memory("Old_Note", scope="agent", terminal_context={"agent_profile": "writer"})
    )
    assert result["key"] == "Old_Note"
    with pytest.raises(MemoryNotFoundError):
        asyncio.run(
            svc.get_memory("Old_Note", scope="agent", terminal_context={"agent_profile": "other"})
        )


def test_project_scope_hand_made_note_opens_and_forgets_by_its_file_name(tmp_path):
    svc = MemoryService(base_dir=tmp_path)
    ctx = {"caller_scope": "project", "cwd": str(tmp_path)}
    asyncio.run(
        svc.store(
            content="project text",
            scope="project",
            memory_type="reference",
            key="oldnote",
            terminal_context=ctx,
        )
    )
    project_id = svc.resolve_scope_id("project", ctx)
    project_dir = tmp_path / str(project_id) / "wiki" / "project"
    _hand_copy(project_dir, "oldnote.md", "Old_Note.md", "project text", "hand project")

    result = asyncio.run(svc.get_memory("Old_Note", scope="project", terminal_context=ctx))
    assert result["key"] == "Old_Note"
    assert "hand project" in result["content"]
    result = asyncio.run(svc.forget("Old_Note", scope="project", terminal_context=ctx))
    assert result.action == "deleted"
    assert not (project_dir / "Old_Note.md").exists()
    assert (project_dir / "oldnote.md").exists()


@pytest.mark.parametrize("canonical_exists", [True, False])
def test_project_forget_refuses_when_hand_made_note_is_in_legacy_alias(
    tmp_path, monkeypatch, canonical_exists
):
    import shutil

    from cli_agent_orchestrator.clients import database

    svc = MemoryService(base_dir=tmp_path / "memory")
    cwd = tmp_path / "project"
    cwd.mkdir()
    ctx = {"caller_scope": "project", "cwd": str(cwd)}
    asyncio.run(
        svc.store(
            content="project text",
            scope="project",
            memory_type="reference",
            key="oldnote",
            terminal_context=ctx,
        )
    )
    project_id = svc.resolve_scope_id("project", ctx)
    legacy_id = "legacy123456"
    monkeypatch.setattr(
        database,
        "list_aliases_for_project",
        lambda pid: (
            [{"project_id": pid, "alias": legacy_id, "kind": "cwd_hash"}]
            if pid == project_id
            else []
        ),
    )
    project_dir = svc.base_dir / str(project_id) / "wiki" / "project"
    legacy_dir = svc.base_dir / legacy_id / "wiki" / "project"
    legacy_dir.mkdir(parents=True)
    _hand_copy(project_dir, "oldnote.md", "Old_Note.md", "project text", "legacy hand note")
    shutil.move(str(project_dir / "Old_Note.md"), str(legacy_dir / "Old_Note.md"))
    if not canonical_exists:
        shutil.rmtree(svc.base_dir / str(project_id))

    result = asyncio.run(svc.get_memory("Old_Note", scope="project", terminal_context=ctx))
    assert result["key"] == "Old_Note"
    assert "legacy hand note" in result["content"]

    with pytest.raises(ValueError, match="legacy project alias folder"):
        asyncio.run(svc.forget("Old_Note", scope="project", terminal_context=ctx))

    assert (legacy_dir / "Old_Note.md").exists()
    if canonical_exists:
        assert "project text" in (project_dir / "oldnote.md").read_text(encoding="utf-8")
        # Forgetting the sanitised note under its own key is still allowed.
        removed = asyncio.run(svc.forget("oldnote", scope="project", terminal_context=ctx))
        assert removed.action == "deleted"
        assert not (project_dir / "oldnote.md").exists()
        assert (legacy_dir / "Old_Note.md").exists()
    else:
        assert not (svc.base_dir / str(project_id)).exists()


def test_vault_mapped_scope_hides_a_retained_hand_made_native_note(notes, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.vault.config import (
        FolderMapping,
        VaultConfig,
        VaultSpec,
    )

    (tmp_path / "vault").mkdir()
    vault = VaultSpec(
        id="handmade",
        root=str(tmp_path / "vault"),
        managed_folder="CAO",
        mappings=[
            FolderMapping(folder="Notes", scope="global", inject=True),
            FolderMapping(folder="CAO", scope="agent", scope_id="writer", writable=True),
        ],
    )
    config = VaultConfig(enabled=True, vaults=[vault])
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)
    topic_dir = _topic_dir(notes)

    with pytest.raises(MemoryNotFoundError):
        asyncio.run(notes.get_memory("Old_Note", scope="global"))
    result = asyncio.run(notes.forget("Old_Note", scope="global"))
    assert result.action == "absent"
    assert (topic_dir / "Old_Note.md").exists()

    # An explicit native target still removes the retained native file.
    result = asyncio.run(notes.forget("Old_Note", scope="global", target="native"))
    assert result.action == "deleted"
    assert not (topic_dir / "Old_Note.md").exists()
    assert (topic_dir / "oldnote.md").exists()


def test_symlinked_hand_made_note_file_is_not_opened_or_forgotten(tmp_path):
    svc = MemoryService(base_dir=tmp_path)
    asyncio.run(
        svc.store(content="oldnote text", scope="global", memory_type="project", key="oldnote")
    )
    topic_dir = _topic_dir(svc)
    outside = tmp_path / "outside.md"
    outside.write_text(
        (topic_dir / "oldnote.md").read_text(encoding="utf-8").replace("oldnote text", "outside"),
        encoding="utf-8",
    )
    (topic_dir / "Old_Note.md").symlink_to(outside)

    result = asyncio.run(svc.get_memory("Old_Note", scope="global"))
    assert result["key"] == "oldnote"
    assert "outside" not in result["content"]
    asyncio.run(svc.forget("Old_Note", scope="global"))
    assert (topic_dir / "Old_Note.md").is_symlink()
    assert outside.exists()


def test_symlinked_session_folder_is_not_opened_or_forgotten(tmp_path):
    svc = MemoryService(base_dir=tmp_path / "memory")
    own = {"session_name": "s1"}
    asyncio.run(
        svc.store(
            content="s1 text",
            scope="session",
            memory_type="reference",
            key="oldnote",
            terminal_context=own,
        )
    )
    session_dir = svc.base_dir / "global" / "wiki" / "session" / "s1"
    _hand_copy(session_dir, "oldnote.md", "Old_Note.md", "s1 text", "outside hand note")
    (session_dir / "oldnote.md").unlink()
    outside = tmp_path / "outside"
    session_dir.rename(outside)
    session_dir.symlink_to(outside, target_is_directory=True)
    outside_note = outside / "Old_Note.md"
    outside_content = outside_note.read_text(encoding="utf-8")

    for scope in ("session", None):
        try:
            result = asyncio.run(svc.get_memory("Old_Note", scope=scope, terminal_context=own))
        except (MemoryNotFoundError, ValueError):
            continue
        assert result["key"] != "Old_Note"
        assert "outside hand note" not in result["content"]

    try:
        asyncio.run(svc.forget("Old_Note", scope="session", terminal_context=own))
    except (MemoryNotFoundError, ValueError):
        pass
    assert session_dir.is_symlink()
    assert outside_note.read_text(encoding="utf-8") == outside_content


def test_vault_bound_forget_refuses_approved_ruling_on_sanitised_key_without_deindexing(
    tmp_path, monkeypatch
):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from cli_agent_orchestrator.clients import database
    from cli_agent_orchestrator.clients.database import Base
    from cli_agent_orchestrator.services import (
        memory_relationship_service,
        memory_service,
        settings_service,
    )
    from cli_agent_orchestrator.services.vault import reader, reconcile
    from cli_agent_orchestrator.services.vault.config import (
        FolderMapping,
        VaultConfig,
        VaultSpec,
    )

    engine = create_engine(f"sqlite:///{tmp_path / 'vault_ruling.db'}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", session_factory)
    monkeypatch.setattr(memory_relationship_service, "SessionLocal", session_factory)
    monkeypatch.setattr(reconcile, "SessionLocal", session_factory)
    monkeypatch.setattr(reader, "SessionLocal", session_factory)
    monkeypatch.setattr(memory_service, "_is_memory_enabled", lambda: True)

    notes_dir = tmp_path / "vault" / "Notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    (notes_dir / "OldNote.md").write_text(
        "---\ncao: {key: oldnote}\n---\nVault standing rule.", encoding="utf-8"
    )
    vault = VaultSpec(
        id="ruling-test",
        root=str(tmp_path / "vault"),
        managed_folder="CAO",
        mappings=[
            FolderMapping(folder="Notes", scope="global", inject=True),
            FolderMapping(folder="CAO", scope="agent", scope_id="writer", writable=True),
        ],
    )
    config = VaultConfig(enabled=True, vaults=[vault])
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)
    monkeypatch.setattr(settings_service, "get_approved_note_rulings", lambda: ["oldnote"])
    reconcile.reconcile(vault, apply=True, run_id="ruling-test")

    svc = MemoryService(base_dir=tmp_path / "native", db_engine=engine)
    before = asyncio.run(svc.get_memory("oldnote", scope="global"))
    assert "Vault standing rule." in before["content"]

    with pytest.raises(ValueError, match="oldnote is an approved standing rule"):
        asyncio.run(svc.forget("Old Note", scope="global"))

    after = asyncio.run(svc.get_memory("oldnote", scope="global"))
    assert "Vault standing rule." in after["content"]
