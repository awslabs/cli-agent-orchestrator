"""Exact-key deletion, cleanup, link purge, read, and restore regressions (#2017)."""

import asyncio
import re
from datetime import datetime, timedelta, timezone

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.cli.commands.memory import delete as cli_delete
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import Base, MemoryRelationshipModel
from cli_agent_orchestrator.plugins import PluginRegistry
from cli_agent_orchestrator.services import (
    cleanup_service,
    memory_relationship_service,
    memory_service,
    settings_service,
)
from cli_agent_orchestrator.services.memory_relationship_service import (
    EdgeInput,
    MemoryRelationshipService,
)
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.services.vault import reader, reconcile
from cli_agent_orchestrator.services.vault.config import FolderMapping, VaultConfig, VaultSpec


def _run(coro):
    return asyncio.run(coro)


def _write_note(path, key: str, body: str, timestamp: str = "2026-12-20T00:00:00Z") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# {key}\n"
        f"<!-- id: 11111111-1111-1111-1111-111111111111 -->\n"
        f"<!-- scope: global -->\n"
        f"<!-- type: reference -->\n\n"
        f"## {timestamp}\n"
        f"{body}\n",
        encoding="utf-8",
    )


def _write_index(index_path, entries: list[tuple[str, str, str, str]]) -> None:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    by_scope: dict[str, list[str]] = {}
    for key, scope, relpath, ts in entries:
        by_scope.setdefault(scope, []).append(
            f"- [{key}]({relpath}) — type:reference tags: ~10tok updated:{ts}"
        )
    lines = ["# Memory Index", ""]
    for scope, scope_lines in by_scope.items():
        lines.append(f"## {scope}")
        lines.extend(scope_lines)
        lines.append("")
    index_path.write_text("\n".join(lines), encoding="utf-8")


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'state.db'}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", session_factory)
    monkeypatch.setattr(memory_relationship_service, "SessionLocal", session_factory)
    monkeypatch.setattr(memory_service, "_is_memory_enabled", lambda: True)
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: VaultConfig(enabled=False))

    base_dir = tmp_path / "memory"
    svc = MemoryService(base_dir=base_dir, db_engine=engine)
    return svc, base_dir, engine, session_factory


def test_cli_delete_removes_only_exact_double_hyphen_note(env, monkeypatch):
    svc, base_dir, _, _ = env
    wiki = base_dir / "global" / "wiki"
    global_dir = wiki / "global"
    _write_note(global_dir / "my-key.md", "my-key", "The colour is blue.")
    _write_note(global_dir / "my--key.md", "my--key", "The colour is red.")
    _write_index(
        wiki / "index.md",
        [
            ("my-key", "global", "global/my-key.md", "2026-12-20T00:00:00Z"),
            ("my--key", "global", "global/my--key.md", "2026-12-20T00:00:00Z"),
        ],
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.memory._get_memory_service", lambda: svc
    )

    runner = CliRunner()
    result = runner.invoke(cli_delete, ["my--key", "--scope", "global", "--yes"])

    assert result.exit_code == 0, result.output
    assert not (global_dir / "my--key.md").exists()
    assert (global_dir / "my-key.md").exists()

    # Repeating delete when my--key is gone must report not found and keep my-key.md.
    second = runner.invoke(cli_delete, ["my--key", "--scope", "global", "--yes"])
    assert second.exit_code != 0
    assert (global_dir / "my-key.md").exists()


def test_cleanup_expired_memories_removes_only_expired_double_hyphen_note(env, monkeypatch):
    svc, base_dir, _, _ = env
    wiki = base_dir / "global" / "wiki"
    session_dir = wiki / "session" / "demo"
    fresh_ts = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_note(session_dir / "my-key.md", "my-key", "Fresh blue.", fresh_ts)
    _write_note(session_dir / "my--key.md", "my--key", "Old red.", "2026-01-01T00:00:00Z")
    _write_index(
        wiki / "index.md",
        [
            ("my-key", "session", "session/demo/my-key.md", fresh_ts),
            ("my--key", "session", "session/demo/my--key.md", "2026-01-01T00:00:00Z"),
        ],
    )
    monkeypatch.setattr(cleanup_service, "MEMORY_BASE_DIR", base_dir)
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.memory_service.MemoryService", lambda *a, **kw: svc
    )

    _run(cleanup_service.cleanup_expired_memories())

    assert not (session_dir / "my--key.md").exists()
    assert (session_dir / "my-key.md").exists()


def test_http_delete_removes_only_exact_double_hyphen_note(env, monkeypatch):
    svc, base_dir, _, _ = env
    wiki = base_dir / "global" / "wiki"
    global_dir = wiki / "global"
    _write_note(global_dir / "my-key.md", "my-key", "Blue.")
    _write_note(global_dir / "my--key.md", "my--key", "Red.")
    _write_index(
        wiki / "index.md",
        [
            ("my-key", "global", "global/my-key.md", "2026-12-20T00:00:00Z"),
            ("my--key", "global", "global/my--key.md", "2026-12-20T00:00:00Z"),
        ],
    )
    monkeypatch.setattr(main.app.state, "plugin_registry", PluginRegistry(), raising=False)
    monkeypatch.setattr(main, "_get_memory_service", lambda: svc)

    client = TestClient(main.app, base_url="http://localhost")
    first = client.delete("/memory/my--key?scope=global")
    assert first.status_code == 200
    assert first.json()["action"] == "deleted"
    assert not (global_dir / "my--key.md").exists()
    assert (global_dir / "my-key.md").exists()

    second = client.delete("/memory/my--key?scope=global")
    assert second.status_code == 404
    assert (global_dir / "my-key.md").exists()


def test_forget_purges_only_double_hyphen_links_and_keeps_single_hyphen_links(env):
    svc, base_dir, _, session_factory = env
    global_dir = base_dir / "global" / "wiki" / "global"
    _write_note(global_dir / "my-key.md", "my-key", "Single.")
    _write_note(global_dir / "my--key.md", "my--key", "Double.")
    _write_note(global_dir / "other.md", "other", "Other.")

    rel_svc = MemoryRelationshipService()
    with session_factory() as db:
        db.add_all(
            [
                MemoryRelationshipModel(
                    scope="global",
                    scope_id="",
                    source_key="my-key",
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

    assert rel_svc.has_rows_for_key("global", None, "my--key") is True

    result = _run(svc.forget("my--key", scope="global"))
    assert result.action == "deleted"

    with session_factory() as db:
        rows = {(r.source_key, r.target_key) for r in db.query(MemoryRelationshipModel).all()}
    assert rows == {("my-key", "other")}
    assert rel_svc.has_rows_for_key("global", None, "my--key") is False
    assert rel_svc.has_rows_for_key("global", None, "my-key") is True


def test_relationship_replace_set_and_clear_source_preserve_native_double_hyphen_key(env):
    svc, _, _, session_factory = env
    for k, body in (("my-key", "Single."), ("my--key", "Double."), ("other", "Other.")):
        _run(svc.store(body, scope="global", memory_type="project", key=k, _exact_key=True))

    rel_svc = MemoryRelationshipService()
    rel_svc.replace_set("global", None, "my-key", "human", "relates_to", [EdgeInput("other")])
    rel_svc.replace_set("global", None, "my--key", "human", "relates_to", [EdgeInput("other")])

    with session_factory() as db:
        rows = {(r.source_key, r.target_key) for r in db.query(MemoryRelationshipModel).all()}
    assert rows == {("my-key", "other"), ("my--key", "other")}

    rel_svc.clear_source("global", None, "my--key", "human")
    with session_factory() as db:
        rows = {(r.source_key, r.target_key) for r in db.query(MemoryRelationshipModel).all()}
    assert rows == {("my-key", "other")}


def test_restore_does_not_fall_back_from_double_hyphen_to_single_hyphen(env, monkeypatch):
    svc, base_dir, _, _ = env
    global_dir = base_dir / "global" / "wiki" / "global"
    _write_note(global_dir / "my-key.md", "my-key", "Single.")
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.is_memory_auto_supersede_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_compile_mode",
        lambda: "append",
    )

    result = _run(svc.restore("my--key", scope="global", version="v1#0:abc"))

    assert result["success"] is False
    assert result["error_kind"] == "not_found"


@pytest.mark.parametrize(
    "exact_key,other_key", [("my--key", "my-key"), (("a" * 59) + "-", "a" * 59)]
)
def test_restore_succeeds_for_exact_double_hyphen_and_trailing_hyphen_keys(
    env, monkeypatch, exact_key, other_key
):
    svc, base_dir, _, _ = env
    global_dir = base_dir / "global" / "wiki" / "global"
    _run(svc.store("Other note.", scope="global", memory_type="project", key=other_key))
    _run(
        svc.store(
            "First version.",
            scope="global",
            memory_type="project",
            key=exact_key,
            _exact_key=True,
        )
    )
    monkeypatch.setattr(settings_service, "is_memory_auto_supersede_enabled", lambda: True)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")

    updated = _run(
        svc.store(
            "Second version.",
            scope="global",
            memory_type="project",
            key=exact_key,
            _exact_key=True,
        )
    )
    assert updated.superseded
    version = re.search(r"version='([^']+)'", updated.superseded[0].undo).group(1)

    restored = _run(svc.restore(exact_key, scope="global", version=version))

    assert restored["success"] is True, restored
    assert "First version." in (global_dir / f"{exact_key}.md").read_text(encoding="utf-8")
    assert "Other note." in (global_dir / f"{other_key}.md").read_text(encoding="utf-8")


def test_forget_deletes_60_char_key_ending_in_hyphen(env):
    svc, base_dir, _, _ = env
    trailing_hyphen_key = ("a" * 59) + "-"
    shorter_key = "a" * 59
    global_dir = base_dir / "global" / "wiki" / "global"
    _write_note(global_dir / f"{trailing_hyphen_key}.md", trailing_hyphen_key, "Trailing hyphen.")
    _write_note(global_dir / f"{shorter_key}.md", shorter_key, "Shorter.")

    result = _run(svc.forget(trailing_hyphen_key, scope="global"))

    assert result.action == "deleted"
    assert not (global_dir / f"{trailing_hyphen_key}.md").exists()
    assert (global_dir / f"{shorter_key}.md").exists()


def test_read_exact_key_prefers_exact_and_falls_back_to_sanitised(env):
    svc, base_dir, _, _ = env
    wiki = base_dir / "global" / "wiki"
    global_dir = wiki / "global"
    trailing_hyphen_key = ("a" * 59) + "-"
    shorter_key = "a" * 59
    _write_note(global_dir / "my-key.md", "my-key", "Single.")
    _write_note(global_dir / f"{shorter_key}.md", shorter_key, "Shorter.")
    _write_note(global_dir / f"{trailing_hyphen_key}.md", trailing_hyphen_key, "Trailing.")
    _write_index(
        wiki / "index.md",
        [
            ("my-key", "global", "global/my-key.md", "2026-12-20T00:00:00Z"),
            (shorter_key, "global", f"global/{shorter_key}.md", "2026-12-20T00:00:00Z"),
            (
                trailing_hyphen_key,
                "global",
                f"global/{trailing_hyphen_key}.md",
                "2026-12-20T00:00:00Z",
            ),
        ],
    )

    fallback = _run(svc.read_exact_key("my--key", scope="global"))
    assert fallback is not None
    assert fallback.key == "my-key"

    found = _run(svc.read_exact_key(trailing_hyphen_key, scope="global"))
    assert found is not None
    assert found.key == trailing_hyphen_key


def test_vault_forget_removes_native_double_hyphen_peer(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'vault_peer.db'}")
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
    (notes_dir / "Double.md").write_text(
        "---\ncao: {key: my--key}\n---\nVault double.", encoding="utf-8"
    )
    vault = VaultSpec(
        id="peer-test",
        root=str(tmp_path / "vault"),
        managed_folder="CAO",
        mappings=[
            FolderMapping(folder="Notes", scope="global", inject=True),
            FolderMapping(folder="CAO", scope="agent", scope_id="writer", writable=True),
        ],
    )
    config = VaultConfig(enabled=True, vaults=[vault])
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)
    reconcile.reconcile(vault, apply=True, run_id="peer-test")

    base_dir = tmp_path / "native"
    global_dir = base_dir / "global" / "wiki" / "global"
    _write_note(global_dir / "my--key.md", "my--key", "Native double peer.")
    _write_note(global_dir / "my-key.md", "my-key", "Native single.")
    svc = MemoryService(base_dir=base_dir, db_engine=engine)

    result = _run(svc.forget("my--key", scope="global"))

    assert result.action == "deleted_and_deindexed"
    assert not (global_dir / "my--key.md").exists()
    assert (global_dir / "my-key.md").exists()
