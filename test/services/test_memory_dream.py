import asyncio
import hashlib
import importlib.util
import re
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from cli_agent_orchestrator.clients.database import Base
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


@pytest.fixture
def source(tmp_path):
    database = tmp_path / "source.sqlite"
    engine = create_engine(f"sqlite:///{database}")
    Base.metadata.create_all(engine)
    service = MemoryService(base_dir=tmp_path / "memory", db_engine=engine)
    return service, database


def _write(service, key, content):
    asyncio.run(service.store(content, scope="global", key=key, memory_type="project"))


def _hash_tree(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_dry_run_does_not_change_source_bytes_or_rows(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import run_dry_run

    service, database = source
    _write(service, "dated-01", "Old episode")
    _write(service, "dated-02", "Next episode")
    before = _hash_tree(service.base_dir)
    with closing_transaction(sqlite3.connect(database)) as connection:
        rows = connection.execute("select * from memory_metadata").fetchall()
        edges = connection.execute("select * from memory_relationships").fetchall()
    run_dry_run(service, "global", None, tmp_path / "scratch", database)
    assert _hash_tree(service.base_dir) == before
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute("select * from memory_metadata").fetchall() == rows
        assert connection.execute("select * from memory_relationships").fetchall() == edges


def test_only_invisible_notes_get_headings(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import find_changes, snapshot_scope

    service, database = source
    _write(service, "visible-note", "Already visible")
    _write(service, "hidden-note", "Unrecoverable compiled digest")
    path = service.get_wiki_path("global", None, "hidden-note")
    path.write_text(
        re.sub(
            r"(?m)^## \d{4}[^\n]+$",
            "## Compiled digest",
            re.sub(r"(?m)^<!-- id: [^\n]+\n", "", path.read_text()),
        ),
        encoding="utf-8",
    )
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    assert [change.key for change in find_changes(snapshot) if change.kind == "heading"] == [
        "hidden-note"
    ]


def test_snapshot_excludes_other_scopes_and_rejects_live_staging(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import snapshot_scope

    service, database = source
    _write(service, "global-note", "Global note")
    asyncio.run(
        service.store(
            "Project note",
            scope="project",
            key="private-project-note",
            memory_type="project",
            terminal_context={"cwd": str(tmp_path)},
        )
    )
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    assert "private-project-note" not in str(_hash_tree(snapshot.candidate_dir))
    with closing_transaction(sqlite3.connect(snapshot.database)) as connection:
        assert connection.execute("SELECT count(*) FROM memory_metadata").fetchone()[0] == 1
    with pytest.raises(ValueError, match="outside"):
        snapshot_scope(service, "global", None, service.base_dir / ".dream", database)


def test_analysis_and_gate_read_only_staged_note_files(source, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.memory_dream import (
        find_changes,
        gate_changes,
        snapshot_scope,
    )

    service, database = source
    _write(service, "staged-note", "Original content")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    original_open = Path.open

    def staged_only(path, mode="r", *args, **kwargs):
        if mode.startswith("r") and service.base_dir in path.parents:
            raise AssertionError("analysis read a source note")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", staged_only)
    gate_changes(snapshot, find_changes(snapshot), lambda state: {"p3": 1.0})


def test_snapshot_skips_orphaned_rows_and_escaping_file_paths(source, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.memory_dream import snapshot_scope

    service, database = source
    _write(service, "escape-note", "Source content")
    service.get_wiki_path("global", None, "escape-note").unlink()
    outside = tmp_path / "outside.md"
    outside.write_text("DO NOT READ", encoding="utf-8")
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute(
            "UPDATE memory_metadata SET file_path=? WHERE key='escape-note'", (str(outside),)
        )
    original_open = Path.open

    def guarded_open(path, mode="r", *args, **kwargs):
        if mode.startswith("r") and path == outside:
            raise AssertionError("snapshot followed an outside metadata path")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    with closing_transaction(sqlite3.connect(snapshot.database)) as connection:
        assert connection.execute("SELECT count(*) FROM memory_metadata").fetchone()[0] == 0


def test_compile_and_recall_never_read_product_staging_directory(source, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import wiki_compiler

    service, _database = source
    _write(service, "ordinary-note", "A unique and ordinary memory")
    stage = tmp_path / "memory-dream"
    stage.mkdir()
    (stage / "ignored.md").write_text("A unique and ordinary memory", encoding="utf-8")
    original_open = Path.open

    def guarded_open(path, mode="r", *args, **kwargs):
        if mode.startswith("r") and stage in path.parents:
            raise AssertionError("recall read dream staging")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)

    async def fake_compile(*args, **kwargs):
        return SimpleNamespace(used_llm=False, fallback_reason="isolated", elapsed_ms=0)

    monkeypatch.setattr(wiki_compiler, "compile", fake_compile)
    asyncio.run(service.compact(scope="global", key="ordinary-note"))
    results = asyncio.run(service.recall(query="unique ordinary", scope="global"))
    assert any(note.key == "ordinary-note" for note in results)


def test_each_change_undo_restores_staging_bytes_and_rows(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import (
        apply_to_staging,
        find_changes,
        snapshot_scope,
        undo_staging,
    )

    service, database = source
    _write(service, "dated-01", "Shared duplicate description with enough words to match")
    _write(service, "dated-02", "Shared duplicate description with enough words to match")
    _write(
        service,
        "link-hub",
        "See [[Dated 01]], [[dated-03]], ![[Dated 01]] and [[../Dated 01]].",
    )
    _write(service, "host-info", "Applies to /home/atlas/fictional/repository")
    _write(service, "host-relative", "Workspace is ~/atlas/repository")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    changes = find_changes(snapshot)
    assert {"episode_group", "duplicate_merge", "link_repoint", "host_applies_to"} <= {
        change.kind for change in changes
    }
    assert sum(change.kind == "host_applies_to" for change in changes) == 2
    for change in changes:
        before = _hash_tree(snapshot.candidate_dir)
        with closing_transaction(sqlite3.connect(snapshot.database)) as connection:
            rows = connection.execute("select * from memory_metadata").fetchall()
            edges = connection.execute("select * from memory_relationships").fetchall()
        undo = apply_to_staging(snapshot, change)
        if change.kind == "link_repoint":
            content = (snapshot.candidate_dir / "memory/global/wiki/global/link-hub.md").read_text()
            assert "[[dated-01]]" in content
            assert "![[Dated 01]]" in content
            assert "[[../Dated 01]]" in content
        if change.kind in {"episode_group", "duplicate_merge"}:
            edge_type = "part_of" if change.kind == "episode_group" else "derived_from"
            with closing_transaction(sqlite3.connect(snapshot.database)) as connection:
                assert connection.execute(
                    "select count(*) from memory_relationships where type=? and origin='dream'",
                    (edge_type,),
                ).fetchone()[0] == len(change.targets)
                assert (
                    connection.execute(
                        "select count(*) from memory_metadata where key=?", (change.key,)
                    ).fetchone()[0]
                    == 1
                )
        undo_staging(snapshot, undo)
        assert _hash_tree(snapshot.candidate_dir) == before
        with closing_transaction(sqlite3.connect(snapshot.database)) as connection:
            assert connection.execute("select * from memory_metadata").fetchall() == rows
            assert connection.execute("select * from memory_relationships").fetchall() == edges


def test_nonconfident_families_are_reported_without_staging(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import (
        find_changes,
        find_deferred,
        snapshot_scope,
    )

    service, database = source
    _write(service, "first-note", "Potential shared content that differs by CASE")
    _write(service, "second-note", "potential shared content that differs by case")
    _write(service, "link-note", "See [[unavailable-note]] for the missing target")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    assert {item.kind for item in find_deferred(snapshot)} == {
        "possible_duplicate",
        "unresolved_link",
    }
    assert all(change.kind != "duplicate_merge" for change in find_changes(snapshot))


def test_phase_chain_groups_all_notes_even_when_prefixes_differ(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import find_changes, snapshot_scope

    service, database = source
    for phase in range(7):
        prefix = "field" if phase < 6 else "followup"
        _write(service, f"{prefix}-801-phase{phase}-note", f"Different fact for phase {phase}")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    groups = [change for change in find_changes(snapshot) if change.kind == "episode_group"]
    assert len(groups) == 1
    assert len(groups[0].targets) == 7


def test_long_episode_families_have_stable_distinct_keys(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import run_dry_run

    service, database = source
    prefix = "long-episode-family-" + "x" * 20
    for family in (prefix + "-alpha", prefix + "-beta"):
        for phase in (1, 2):
            _write(service, f"{family}-{phase}", f"Different fact for {family} phase {phase}")
    reports = [
        run_dry_run(
            service,
            "global",
            None,
            tmp_path / f"scratch-{number}",
            database,
            scorer=lambda _: {"p3": 1.0},
        )
        for number in (1, 2)
    ]
    keys = [
        {change.key for change in report.gate.approved if change.kind == "episode_group"}
        for report in reports
    ]
    assert keys[0] == keys[1]
    assert len(keys[0]) == 2
    assert all(len(key) <= 60 for key in keys[0])


def test_existing_generated_episode_key_is_blocked_not_fatal(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import (
        find_changes,
        run_dry_run,
        snapshot_scope,
    )

    service, database = source
    _write(service, "known-family-1", "First episode")
    _write(service, "known-family-2", "Second episode")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "seed", database)
    key = next(change.key for change in find_changes(snapshot) if change.kind == "episode_group")
    _write(service, key, "Existing authored note must not be overwritten")
    report = run_dry_run(
        service, "global", None, tmp_path / "scratch", database, scorer=lambda _: {"p3": 1.0}
    )
    assert any(
        change.key == key and "already exists" in change.evidence for change in report.gate.blocked
    )


def test_gate_blocks_regressing_change(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import (
        DreamChange,
        gate_changes,
        snapshot_scope,
    )

    service, database = source
    _write(service, "target", "Precise target fact")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    change = DreamChange("heading", "target", "evidence", "destroy keyword ranking")

    def regression(_snapshot):
        return (
            {"p1": 0.0, "p3": 0.0}
            if "destroy"
            in _snapshot.candidate_dir.joinpath("memory/global/wiki/global/target.md").read_text()
            else {"p1": 1.0, "p3": 1.0}
        )

    result = gate_changes(snapshot, [change], regression)
    assert [blocked.kind for blocked in result.blocked] == ["heading"]
    assert not result.approved


def test_real_recall_p3_regression_is_blocked(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import (
        DreamChange,
        gate_changes,
        snapshot_scope,
    )

    service, database = source
    _write(service, "target-note", "Unique plum comet for retrieval")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    snapshot = replace(snapshot, probes=(("unique plum comet", "target-note"),))
    change = DreamChange("heading", "target-note", "seeded regression", "Unrelated replacement")

    result = gate_changes(snapshot, [change])

    assert result.before["p3"] == 1.0
    assert result.after["p3"] == 1.0
    assert result.blocked == (change,)


def test_gate_blocks_regression_against_previous_approved_change(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import (
        DreamChange,
        gate_changes,
        snapshot_scope,
    )

    service, database = source
    _write(service, "stable-target", "Original content")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    gain = DreamChange("heading", "stable-target", "seed", "gain")
    loss = DreamChange("heading", "stable-target", "seed", "loss")

    def scorer(state):
        path = state.candidate_dir / "memory/global/wiki/global/stable-target.md"
        return {"p3": {"gain": 1.0, "loss": 0.0}.get(path.read_text(), 0.5)}

    result = gate_changes(snapshot, [gain, loss], scorer)
    assert result.approved == (gain,)
    assert result.blocked == (loss,)
    assert result.after["p3"] == 1.0


def test_p1_drop_does_not_block_p3_stable_change(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import (
        DreamChange,
        gate_changes,
        snapshot_scope,
    )

    service, database = source
    _write(service, "stable-target", "Target note")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    change = DreamChange("heading", "stable-target", "seed", "replacement")
    result = gate_changes(
        snapshot,
        [change],
        lambda state: {
            "p1": 0.0 if state.candidate_dir == snapshot.candidate_dir else 1.0,
            "p3": 1.0,
        },
    )
    assert result.approved == (change,)


def test_multihop_regression_blocks_even_when_p3_is_stable(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import (
        DreamChange,
        gate_changes,
        snapshot_scope,
    )

    service, database = source
    _write(service, "gold-target", "Original content")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    change = DreamChange("heading", "gold-target", "seed", "replacement")
    result = gate_changes(
        snapshot,
        [change],
        lambda state: {
            "p3": 1.0,
            "multihop_full": 0.0 if state.candidate_dir == snapshot.candidate_dir else 1.0,
        },
    )
    assert result.blocked == (change,)


def test_zero_probes_fail_closed(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import gate_changes, snapshot_scope

    service, database = source
    _write(service, "single", "No query tokens")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    with pytest.raises(ValueError, match="without gold"):
        gate_changes(snapshot, [])


def test_empty_recall_baseline_blocks_all_changes_with_reason(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import (
        DreamChange,
        gate_changes,
        snapshot_scope,
    )

    service, database = source
    _write(service, "target", "Original")
    snapshot = snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    before = _hash_tree(snapshot.candidate_dir)
    change = DreamChange("heading", "target", "fixture", "Replacement")
    result = gate_changes(snapshot, [change], lambda _: {"p1": 0.0, "p3": 0.0})
    assert result.approved == ()
    assert result.blocked == (change,)
    assert result.reason == "baseline p@3 is zero; recall gate not measured"
    assert _hash_tree(snapshot.candidate_dir) == before
    measured = gate_changes(snapshot, [change], lambda _: {"p1": 1.0, "p3": 1.0})
    assert measured.approved == (change,)
    assert measured.reason is None


def test_memory_disabled_refuses_dream_before_staging(source, tmp_path, monkeypatch):
    from click.testing import CliRunner

    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.cli.commands import memory as memory_commands
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.memory_dream import run_dry_run

    service, database = source
    _write(service, "target", "A memory for a disabled dream")
    monkeypatch.setattr(settings_service, "get_memory_settings", lambda: {"enabled": False})
    staging = tmp_path / "staging"
    with pytest.raises(ValueError, match="memory is disabled"):
        run_dry_run(service, "global", None, staging, database)
    assert not staging.exists()
    monkeypatch.setattr(constants, "DATABASE_FILE", database)
    monkeypatch.setattr(memory_commands, "_get_memory_service", lambda: service)
    result = CliRunner().invoke(
        memory_commands.memory, ["dream", "--dry-run", "--staging-root", str(staging)]
    )
    assert result.exit_code != 0
    assert "memory is disabled" in result.output
    assert not staging.exists()


def test_cli_reports_unmeasured_recall_gate(source, tmp_path, monkeypatch):
    from click.testing import CliRunner

    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.cli.commands import memory as memory_commands
    from cli_agent_orchestrator.services import memory_dream

    service, database = source
    _write(service, "host-note", "Only applies on ~/fixture/host")
    monkeypatch.setattr(constants, "DATABASE_FILE", database)
    monkeypatch.setattr(memory_commands, "_get_memory_service", lambda: service)
    monkeypatch.setattr(memory_dream, "_score", lambda _: {"p1": 0.0, "p3": 0.0})
    result = CliRunner().invoke(
        memory_commands.memory,
        ["dream", "--dry-run", "--staging-root", str(tmp_path / "scratch")],
    )
    assert result.exit_code == 0, result.output
    assert "approved=0 blocked=1" in result.output
    assert "gate_reason=baseline p@3 is zero; recall gate not measured" in result.output


def test_scorer_uses_configured_recall_ranking():
    from cli_agent_orchestrator.services.memory_eval_scoring import score_recall

    class Stub:
        def __init__(self):
            self.calls = []

        async def recall(self, **kwargs):
            self.calls.append(kwargs)
            return [type("Note", (), {"key": "gold", "is_related": False})()]

    stub = Stub()
    assert asyncio.run(
        score_recall(stub, [("gold", "gold")], scope="global", context={}, sort_by="bm25")
    ) == {"p1": 1.0, "p3": 1.0}
    assert stub.calls[0]["search_mode"] == "bm25"
    assert stub.calls[0]["sort_by"] == "recency"
    assert stub.calls[0]["record_access"] is False
    asyncio.run(
        score_recall(stub, [("gold", "gold")], scope="global", context={}, sort_by="recency")
    )
    assert stub.calls[1]["search_mode"] == "hybrid"


def test_dream_setting_validated_without_live_settings(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "SETTINGS_FILE", tmp_path / "settings.json")
    assert settings_service.get_memory_settings()["dream"]["retention_days"] == 7
    for bad in (-1, True, "7", 2.0):
        with pytest.raises(ValueError, match="dream.retention_days"):
            settings_service.set_memory_setting("dream.retention_days", bad)
    assert settings_service.set_memory_setting("dream.retention_days", 2)["dream"] == {
        "retention_days": 2
    }


def test_oversized_retention_is_rejected_at_setting_and_dream_run(source, tmp_path, monkeypatch):
    from click.testing import CliRunner

    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.cli.commands import memory as memory_commands
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.memory_dream import run_dry_run

    monkeypatch.setattr(settings_service, "SETTINGS_FILE", tmp_path / "settings.json")
    with pytest.raises(ValueError, match="dream.retention_days"):
        settings_service.set_memory_setting("dream.retention_days", 1_000_000)
    service, database = source
    _write(service, "target", "A memory for the retention boundary")
    staging = tmp_path / "staging"
    staging.mkdir()
    with pytest.raises(ValueError, match="dream.retention_days"):
        run_dry_run(service, "global", None, staging, database, retention_days=1_000_000)
    assert list(staging.iterdir()) == []
    monkeypatch.setattr(
        settings_service,
        "get_memory_settings",
        lambda: {"enabled": True, "dream": {"retention_days": 1_000_000}},
    )
    monkeypatch.setattr(constants, "DATABASE_FILE", database)
    monkeypatch.setattr(memory_commands, "_get_memory_service", lambda: service)
    result = CliRunner().invoke(
        memory_commands.memory, ["dream", "--dry-run", "--staging-root", str(staging)]
    )
    assert result.exit_code != 0
    assert "dream.retention_days" in result.output
    assert not list(staging.iterdir())


def test_cli_requires_dry_run_and_has_scratch_option(source, tmp_path, monkeypatch):
    from click.testing import CliRunner

    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.cli.commands import memory as memory_commands

    service, database = source
    _write(service, "cli-target", "A safe scope memory")
    monkeypatch.setattr(constants, "DATABASE_FILE", database)
    monkeypatch.setattr(memory_commands, "_get_memory_service", lambda: service)

    runner = CliRunner()
    assert "--staging-root" in runner.invoke(memory_commands.memory, ["dream", "--help"]).output
    result = runner.invoke(memory_commands.memory, ["dream"])
    assert result.exit_code != 0
    assert "--dry-run" in result.output
    before = _hash_tree(service.base_dir)
    result = runner.invoke(
        memory_commands.memory, ["dream", "--dry-run", "--staging-root", str(tmp_path / "scratch")]
    )
    assert result.exit_code == 0, result.output
    assert "DRY-RUN scope=global" in result.output
    assert "deferred_counts=" in result.output
    assert _hash_tree(service.base_dir) == before


def test_source_hash_check_rejects_concurrent_change(source, tmp_path):
    from cli_agent_orchestrator.services.memory_dream import run_dry_run

    service, database = source
    _write(service, "change-me", "Original content")

    def concurrent_change(_snapshot):
        path = service.get_wiki_path("global", None, "change-me")
        path.write_text(path.read_text() + " edited", encoding="utf-8")
        return {"p3": 1.0}

    with pytest.raises(ValueError, match="source memory changed"):
        run_dry_run(
            service, "global", None, tmp_path / "scratch", database, scorer=concurrent_change
        )


def test_retention_sweeps_only_owned_dirs(tmp_path):
    from cli_agent_orchestrator.services.memory_dream import sweep_staging

    root = tmp_path / "memory-dream"
    root.mkdir()
    old = root / "dream-20200101T000000Z-12345678"
    old.mkdir()
    (old / ".dream-owner").write_text("dream-v1\n")
    foreign = root / "other"
    foreign.mkdir()
    unowned = root / "dream-20200101T000000Z-1234abcd"
    unowned.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "dream-20200101T000000Z-deadbeef").symlink_to(outside, target_is_directory=True)
    assert sweep_staging(root, 7) == 1
    assert not old.exists() and foreign.exists() and outside.exists() and unowned.exists()


def test_derived_relationship_vocabulary():
    from cli_agent_orchestrator.models.relationship import VALID_ORIGINS, VALID_TYPES

    assert {"derived_from", "part_of"} <= VALID_TYPES
    assert "dream" in VALID_ORIGINS


def _mutant(tmp_path, old, new):
    import cli_agent_orchestrator.services.memory_dream as production

    source = Path(production.__file__).read_text(encoding="utf-8")
    assert old in source
    path = tmp_path / "memory_dream_mutant.py"
    path.write_text(source.replace(old, new, 1), encoding="utf-8")
    name = "cli_agent_orchestrator.services.memory_dream_mutant"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_scratch_mutant_gate_is_killed(source, tmp_path):
    mutant = _mutant(
        tmp_path,
        "if any(after[metric] < current[metric] for metric in gate_metrics):",
        "if False and any(after[metric] < current[metric] for metric in gate_metrics):",
    )
    service, database = source
    _write(service, "target-key", "Original")
    snapshot = mutant.snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    change = mutant.DreamChange("heading", "target-key", "seed", "replacement")

    def score(state):
        return {"p3": 0.0 if state.candidate_dir == snapshot.candidate_dir else 1.0}

    with pytest.raises(AssertionError):
        assert not mutant.gate_changes(snapshot, [change], score).approved


def test_scratch_mutant_empty_baseline_gate_is_killed(source, tmp_path):
    mutant = _mutant(
        tmp_path,
        'if before["p3"] <= 0:',
        'if False and before["p3"] <= 0:',
    )
    service, database = source
    _write(service, "target-key", "Original")
    snapshot = mutant.snapshot_scope(service, "global", None, tmp_path / "scratch", database)
    change = mutant.DreamChange("heading", "target-key", "seed", "Replacement")
    with pytest.raises(AssertionError):
        assert not mutant.gate_changes(snapshot, [change], lambda _: {"p3": 0.0}).approved


def test_scratch_mutant_hash_check_is_killed(source, tmp_path):
    mutant = _mutant(
        tmp_path,
        "if _scope_fingerprint(service, scope, scope_id, database) != before:",
        "if False and _scope_fingerprint(service, scope, scope_id, database) != before:",
    )
    service, database = source
    _write(service, "target-key", "Original")

    def corrupt(_snapshot):
        path = service.get_wiki_path("global", None, "target-key")
        path.write_text(path.read_text() + " changed", encoding="utf-8")
        return {"p3": 1.0}

    try:
        mutant.run_dry_run(service, "global", None, tmp_path / "scratch", database, scorer=corrupt)
    except ValueError:
        detected = True
    else:
        detected = False
    with pytest.raises(AssertionError):
        assert detected


def test_scratch_mutant_retention_filter_is_killed(tmp_path):
    mutant = _mutant(
        tmp_path,
        "path.is_symlink()\n            or not path.is_dir()",
        "False\n            or not path.is_dir()",
    )
    root = tmp_path / "memory-dream"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".dream-owner").write_text("dream-v1\n")
    (root / "dream-20200101T000000Z-deadbeef").symlink_to(outside, target_is_directory=True)
    with pytest.raises((AssertionError, OSError)):
        assert mutant.sweep_staging(root, 7) == 0
