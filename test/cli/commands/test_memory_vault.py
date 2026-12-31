"""CLI boundary tests for the local-only vault maintenance commands."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands.config import config
from cli_agent_orchestrator.cli.commands.memory import memory
from cli_agent_orchestrator.services.vault.binding import VaultBinding
from cli_agent_orchestrator.services.vault.migrate import MigrationReport
from cli_agent_orchestrator.services.vault.reconcile import ReconcileReport
from cli_agent_orchestrator.services.vault.status import VaultStatus


def _config(vault: object) -> SimpleNamespace:
    return SimpleNamespace(enabled=True, vaults=[vault])


def _binding(vault: object) -> VaultBinding:
    mapping = SimpleNamespace(writable=True)
    return VaultBinding(
        scope="global",
        scope_id=None,
        vault_id="vault",
        root="/fixture/vault",
        mapping=mapping,
    )


def test_vault_status_labels_unmapped_writes_as_process_local(monkeypatch) -> None:
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.vault import status

    configured_vault = SimpleNamespace(id="vault")
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: _config(configured_vault))
    monkeypatch.setattr(
        status,
        "get_vault_status",
        lambda _config: (
            VaultStatus(
                "vault",
                (("indexed", 2),),
                (),
                (),
                7,
                1,
                0,
                0,
                (),
                (("Archive (project:alpha) inert: recall=off inject=off write=off", 3),),
                (("active", 2), ("inconsistent", 1)),
                6,
            ),
        ),
    )

    result = CliRunner().invoke(memory, ["vault", "status"])

    assert result.exit_code == 0
    assert (
        "process_local_unmapped_project_writes: unavailable in a fresh CLI process" in result.output
    )
    assert (
        "process_local_unmapped_project_identities: unavailable in a fresh CLI process"
        in result.output
    )
    assert "7" not in result.output
    assert (
        "mapping: Archive (project:alpha) inert: recall=off inject=off write=off; "
        "residual_rows=3" in result.output
    )
    assert "migration_receipts: active=2, inconsistent=1" in result.output
    assert (
        "process_local_boundary_write_refusals: unavailable in a fresh CLI process" in result.output
    )
    assert "6" not in result.output


def test_vault_scan_is_read_only_and_accepts_dry_run(monkeypatch) -> None:
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.vault import scan

    configured_vault = SimpleNamespace(id="vault")
    scanned = []
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: _config(configured_vault))
    monkeypatch.setattr(
        scan,
        "scan_vault",
        lambda vault: scanned.append(vault)
        or SimpleNamespace(notes=(), total_bytes_scanned=0, max_total_bytes=1024),
    )

    result = CliRunner().invoke(memory, ["vault", "scan", "--dry-run"])

    assert result.exit_code == 0
    assert scanned == [configured_vault]
    assert "Scanned 0 note(s)" in result.output


def test_vault_reconcile_defaults_to_dry_run_and_forwards_apply(monkeypatch) -> None:
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.vault import reconcile

    configured_vault = SimpleNamespace(id="vault")
    calls = []
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: _config(configured_vault))
    monkeypatch.setattr(
        reconcile,
        "reconcile",
        lambda vault, *, apply: calls.append((vault, apply))
        or ReconcileReport("vault", "run", 0, 0, 0, 0, 0, False),
    )

    dry_run = CliRunner().invoke(memory, ["vault", "reconcile"])
    applied = CliRunner().invoke(memory, ["vault", "reconcile", "--apply"])

    assert dry_run.exit_code == 0
    assert applied.exit_code == 0
    assert calls == [(configured_vault, False), (configured_vault, True)]


def test_vault_rebuild_requires_apply_and_names_access_count_reset(monkeypatch) -> None:
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.vault import reconcile

    configured_vault = SimpleNamespace(id="vault")
    rebuilt = []
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: _config(configured_vault))
    monkeypatch.setattr(
        reconcile,
        "rebuild",
        lambda vault: rebuilt.append(vault) or ReconcileReport("vault", "run", 0, 0, 0, 0, 0, True),
    )

    refused = CliRunner().invoke(memory, ["vault", "rebuild"])
    applied = CliRunner().invoke(memory, ["vault", "rebuild", "--apply"])
    help_result = CliRunner().invoke(memory, ["vault", "rebuild", "--help"])

    assert refused.exit_code != 0
    assert "--apply is required" in refused.output
    assert applied.exit_code == 0
    assert rebuilt == [configured_vault]
    assert "vault access counts reset" in help_result.output


def test_vault_migrate_forwards_dry_run_apply_and_confirmed_delete(monkeypatch) -> None:
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.vault import binding, migrate

    configured_vault = SimpleNamespace(id="vault")
    bound = _binding(configured_vault)
    calls = []
    service = MagicMock()
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: _config(configured_vault))
    monkeypatch.setattr(binding, "resolve", lambda *_args, **_kwargs: bound)
    monkeypatch.setattr(
        migrate,
        "migrate_scope",
        lambda *args, **kwargs: calls.append((args, kwargs))
        or MigrationReport(dry_run=not kwargs["apply"]),
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.memory._get_memory_service",
        lambda: service,
    )

    dry_run = CliRunner().invoke(memory, ["vault", "migrate", "--scope", "global"])
    applied = CliRunner().invoke(memory, ["vault", "migrate", "--scope", "global", "--apply"])
    deleted = CliRunner().invoke(
        memory,
        [
            "vault",
            "migrate",
            "--scope",
            "global",
            "--apply",
            "--delete-source",
            "--confirm-delete-source",
        ],
    )

    assert dry_run.exit_code == 0
    assert applied.exit_code == 0
    assert deleted.exit_code == 0
    assert [kwargs["apply"] for _args, kwargs in calls] == [False, True, True]
    assert [kwargs["delete_source"] for _args, kwargs in calls] == [False, False, True]
    assert [kwargs["confirm_delete_source"] for _args, kwargs in calls] == [False, False, True]


@pytest.mark.parametrize("problem", ["source_kept", "errors", None])
def test_vault_migrate_with_delete_source_fails_if_a_note_is_not_moved(
    monkeypatch, problem
) -> None:
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.vault import binding, migrate

    configured_vault = SimpleNamespace(id="vault")
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: _config(configured_vault))
    monkeypatch.setattr(binding, "resolve", lambda *_a, **_k: _binding(configured_vault))
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.memory._get_memory_service", lambda: MagicMock()
    )

    def report(*_args, apply, delete_source, **_kwargs):
        result = MigrationReport(planned=1, dry_run=not apply)
        if problem == "source_kept" and (delete_source or not apply):
            result.source_kept["ports"] = "REASON"
        if problem == "errors":
            result.failed, result.errors = 1, {"ports": "REASON"}
        return result

    monkeypatch.setattr(migrate, "migrate_scope", report)
    args = ["vault", "migrate", "--scope", "global"]
    delete = ["--apply", "--delete-source", "--confirm-delete-source"]

    dry_run, plain, deleted = (
        CliRunner().invoke(memory, args + more) for more in ([], ["--apply"], delete)
    )

    assert (dry_run.exit_code, plain.exit_code) == (0, 0)
    assert "ot a complete move" not in plain.output
    assert deleted.exit_code == (1 if problem else 0)
    assert ("Error: Not a complete move" in deleted.output) is bool(problem)
    assert ("would not be a complete move" in dry_run.output) is bool(problem)
    if problem:
        assert "REASON" in deleted.output and "REASON" in dry_run.output


def test_vault_migrate_delete_source_requires_both_named_flags() -> None:
    runner = CliRunner()

    missing_apply = runner.invoke(
        memory,
        ["vault", "migrate", "--scope", "global", "--delete-source"],
    )
    missing_confirmation = runner.invoke(
        memory,
        ["vault", "migrate", "--scope", "global", "--apply", "--delete-source"],
    )

    assert missing_apply.exit_code != 0
    assert "--delete-source requires --apply" in missing_apply.output
    assert missing_confirmation.exit_code != 0
    assert "--delete-source requires --confirm-delete-source" in missing_confirmation.output


@pytest.fixture
def state_migration(tmp_path, monkeypatch, isolated_memory_db):
    from cli_agent_orchestrator.clients import database
    from cli_agent_orchestrator.services import memory_relationship_service, memory_service
    from cli_agent_orchestrator.services.vault import migrate, reconcile, vault_lock

    base = tmp_path / "memory"
    monkeypatch.setattr(memory_service, "MEMORY_BASE_DIR", base)
    monkeypatch.setattr(migrate, "MEMORY_BASE_DIR", base)
    monkeypatch.setattr(reconcile, "SessionLocal", database.SessionLocal)
    monkeypatch.setattr(memory_relationship_service, "SessionLocal", database.SessionLocal)
    monkeypatch.setattr(vault_lock, "LOCK_DIR", tmp_path / "locks")

    def prepare(scope):
        service = memory_service.MemoryService()
        scope_id = "reviewer" if scope == "agent" else None
        context = {"agent_profile": scope_id} if scope_id else None
        if scope == "project":
            monkeypatch.chdir(tmp_path)
            context = {"cwd": str(tmp_path)}
            scope_id = service.resolve_scope_id(scope, context)
            assert scope_id is not None
        for key, content, kind in (
            ("state-note", "ZZ-STATE-MARKER", "state"),
            ("keep-note", "Note to migrate", None),
        ):
            asyncio.run(
                service.store(
                    content,
                    scope=scope,
                    key=key,
                    kind=kind,
                    terminal_context=context,
                    _background_compile=False,
                )
            )

        root = tmp_path / "vault"
        managed = root / "Notes"
        managed.mkdir(parents=True)
        mapping = {"folder": "Notes", "scope": scope, "writable": True}
        if scope_id:
            mapping["scope_id"] = scope_id
        vault = {
            "id": "test-vault",
            "root": str(root),
            "managed_folder": "Notes",
            "mappings": [mapping],
        }

        def set_mapping(enabled):
            result = CliRunner().invoke(
                config, ["set", "memory.vault", json.dumps({"enabled": enabled, "vaults": [vault]})]
            )
            assert result.exit_code == 0, result.output

        set_mapping(True)
        args = ["vault", "migrate", "--scope", scope, "--apply"]
        if scope_id:
            args += ["--scope-id", scope_id]
        return (
            set_mapping,
            args,
            service.get_wiki_path(scope, scope_id, "state-note"),
            managed,
            context,
        )

    return prepare


@pytest.mark.parametrize(
    ("scope", "removal"),
    [
        ("global", "`cao memory delete KEY --scope global`"),
        ("project", "`cao memory delete KEY --scope project` from the project's folder"),
        ("agent", 'memory_forget with scope "agent"'),
    ],
)
def test_vault_migrate_recovers_after_native_state_note_removal(
    state_migration, monkeypatch, scope, removal
) -> None:
    set_mapping, args, native, managed, context = state_migration(scope)
    runner = CliRunner()
    refused = runner.invoke(memory, args)
    assert refused.exit_code == 1
    assert "state notes cannot be migrated (keys: state-note)" in refused.output
    assert "ZZ-STATE-MARKER" not in refused.output
    assert "After unmapping the vault" in refused.output
    assert removal in refused.output
    assert "docs/memory.md#removing-state-notes-before-vault-migration" in refused.output
    assert not list(managed.glob("*.md"))

    set_mapping(False)
    if scope == "agent":
        from cli_agent_orchestrator.mcp_server import server

        monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: context)
        forgotten = asyncio.run(server.memory_forget(key="state-note", scope="agent"))
        assert forgotten["success"] and forgotten["action"] == "deleted", forgotten
    else:
        deleted = runner.invoke(memory, ["delete", "state-note", "--scope", scope, "--yes"])
        assert deleted.exit_code == 0, deleted.output
    assert not native.exists()

    set_mapping(True)
    migrated = runner.invoke(memory, args)
    assert migrated.exit_code == 0, migrated.output
    assert "migrated: 1" in migrated.output
    assert "failed: 0" in migrated.output
    assert {path.name for path in managed.glob("*.md")} == {"keep-note.md"}


def test_vault_migrate_still_refuses_after_deleting_while_mapped(state_migration) -> None:
    _set_mapping, args, native, managed, _context = state_migration("global")
    original = native.read_bytes()
    runner = CliRunner()
    deleted = runner.invoke(memory, ["delete", "state-note", "--scope", "global", "--yes"])
    assert deleted.exit_code == 1
    assert "not found in scope 'global'" in deleted.output
    assert native.read_bytes() == original
    refused = runner.invoke(memory, args)
    assert refused.exit_code == 1
    assert "state notes cannot be migrated (keys: state-note)" in refused.output
    assert not list(managed.glob("*.md"))


class _FakeVaultSettings:
    """Stand-in for settings_service vault reads/writes during init."""

    def __init__(
        self, existing_vaults=(), unreadable=False, save_error=None, enabled=True, invalid=False
    ):
        self.existing_vaults = list(existing_vaults)
        self.unreadable = unreadable
        self.save_error = save_error
        self.enabled = enabled
        self.invalid = invalid
        self.saved = None

    def settings_readable(self):
        return not self.unreadable

    def get_vault_config(self, *, canonicalize=True):
        # Match the real reader: lenient, unreadable looks like no config.
        if self.unreadable and self.saved is None:
            return SimpleNamespace(enabled=False, vaults=[])
        if self.invalid and self.saved is None:
            # Readable JSON, invalid memory.vault object: the real reader
            # raises when validating it.
            raise ValueError("vaults.0.root: field required")
        vaults = self.existing_vaults
        if self.saved is not None:
            vaults = [SimpleNamespace(id=self.saved["vaults"][0]["id"])]
        return SimpleNamespace(enabled=self.enabled and bool(vaults), vaults=vaults)

    def set_memory_setting(self, key, value):
        assert key == "vault"
        if self.save_error is not None:
            raise self.save_error
        self.saved = value
        return {"vault": value}


def _install_fake_settings(monkeypatch, fake):
    from cli_agent_orchestrator.services import memory_service, settings_service

    monkeypatch.setattr(settings_service, "get_vault_config", fake.get_vault_config)
    monkeypatch.setattr(settings_service, "settings_readable", fake.settings_readable)
    monkeypatch.setattr(settings_service, "set_memory_setting", fake.set_memory_setting)
    monkeypatch.setattr(
        memory_service, "resolve_project_id", lambda cwd: f"project-from-{cwd.name}"
    )


def test_vault_init_builds_object_and_creates_managed_folder(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    (root / "Notes").mkdir(parents=True)
    (root / "Projects" / "cao").mkdir(parents=True)
    project_dir = tmp_path / "repo"
    project_dir.mkdir()

    result = CliRunner().invoke(
        memory,
        [
            "vault",
            "init",
            str(root),
            "--map",
            "Notes:global",
            "--map",
            "Projects/cao:project",
            "--managed",
            "Notes/_cao",
            "--project-dir",
            str(project_dir),
        ],
    )

    assert result.exit_code == 0, result.output
    assert (root / "Notes" / "_cao").is_dir()
    vault = fake.saved["vaults"][0]
    assert fake.saved["enabled"] is True
    assert vault["id"] == "knowledge-vault"
    assert vault["root"] == str(root.resolve())
    assert vault["managed_folder"] == "Notes/_cao"
    assert vault["mappings"] == [
        {"folder": "Notes", "scope": "global", "writable": True},
        {
            "folder": "Projects/cao",
            "scope": "project",
            "writable": False,
            "scope_id": "project-from-repo",
        },
    ]
    assert "mapping: Projects/cao (project:project-from-repo)" in result.output
    assert (
        "warning: mapping 'Projects/cao' (project) is read-only; "
        "agent stores for this scope will be refused" in result.output
    )
    assert "Next: cao memory vault reconcile --apply" in result.output


def test_vault_init_refuses_to_replace_configured_vault(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings(existing_vaults=[SimpleNamespace(id="old")])
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    root.mkdir()

    result = CliRunner().invoke(
        memory,
        ["vault", "init", str(root), "--map", "Notes:global", "--managed", "Notes/_cao"],
    )

    assert result.exit_code != 0
    assert "already configured" in result.output
    assert "--force" in result.output
    assert fake.saved is None
    assert not (root / "Notes").exists()


def test_vault_init_force_replaces_and_supports_agent_mapping(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings(existing_vaults=[SimpleNamespace(id="old")])
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    (root / "_cao").mkdir(parents=True)
    (root / "Agents" / "reviewer").mkdir(parents=True)

    result = CliRunner().invoke(
        memory,
        [
            "vault",
            "init",
            str(root),
            "--map",
            "_cao:global",
            "--map",
            "Agents/reviewer:agent:reviewer",
            "--managed",
            "_cao",
            "--id",
            "my-vault",
            "--force",
        ],
    )

    assert result.exit_code == 0, result.output
    vault = fake.saved["vaults"][0]
    assert vault["id"] == "my-vault"
    assert vault["mappings"][1]["scope_id"] == "reviewer"
    assert (root / "_cao").is_dir()


def test_vault_init_requires_existing_root(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)

    result = CliRunner().invoke(
        memory,
        [
            "vault",
            "init",
            str(tmp_path / "missing"),
            "--map",
            "Notes:global",
            "--managed",
            "Notes/_cao",
        ],
    )

    assert result.exit_code != 0
    assert "does not exist" in result.output
    assert fake.saved is None


def test_vault_init_managed_must_lie_inside_a_mapping(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    root.mkdir()

    result = CliRunner().invoke(
        memory,
        ["vault", "init", str(root), "--map", "Notes:global", "--managed", "Elsewhere/_cao"],
    )

    assert result.exit_code != 0
    assert "exactly one --map folder" in result.output
    assert fake.saved is None
    assert not (root / "Elsewhere").exists()


def test_vault_init_rejects_bad_map_values(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    root.mkdir()

    for bad_map in ("Notes", "Notes:session", "Agents/reviewer:agent"):
        result = CliRunner().invoke(
            memory,
            ["vault", "init", str(root), "--map", bad_map, "--managed", "Notes/_cao"],
        )
        assert result.exit_code != 0, bad_map
        assert "invalid --map" in result.output
    assert fake.saved is None


def test_vault_init_invalid_object_creates_nothing(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    root.mkdir()

    result = CliRunner().invoke(
        memory,
        [
            "vault",
            "init",
            str(root),
            "--map",
            "Notes:global",
            "--map",
            "Archive:global",
            "--managed",
            "Notes/_cao",
        ],
    )

    assert result.exit_code != 0
    assert "invalid vault configuration" in result.output
    assert fake.saved is None
    assert not (root / "Notes").exists()


def test_vault_init_single_writable_mapping_has_no_read_only_warning(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    (root / "Projects" / "cao").mkdir(parents=True)

    result = CliRunner().invoke(
        memory,
        [
            "vault",
            "init",
            str(root),
            "--map",
            "Projects/cao:project",
            "--managed",
            "Projects/cao/_cao",
            "--project-dir",
            str(tmp_path),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "read-only" not in result.output


def _init_args(root, *extra):
    return [
        "vault",
        "init",
        str(root),
        "--map",
        "Notes:global",
        "--managed",
        "Notes/_cao",
        *extra,
    ]


def test_vault_init_refuses_managed_folder_escaping_root_via_symlink(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "Notes").symlink_to(outside, target_is_directory=True)

    result = CliRunner().invoke(memory, _init_args(root))

    assert result.exit_code != 0
    assert "resolves outside the vault root" in result.output
    assert fake.saved is None
    assert not (outside / "_cao").exists()


def test_vault_init_refuses_unreadable_existing_config(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings(unreadable=True)
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    (root / "Notes").mkdir(parents=True)

    refused = CliRunner().invoke(memory, _init_args(root))
    forced = CliRunner().invoke(memory, _init_args(root, "--force"))

    # Refused early, before creating the managed folder; --force cannot
    # replace an unreadable settings.json either (fail-closed rewrite).
    assert refused.exit_code != 0
    assert "existing settings.json is unreadable" in refused.output
    assert forced.exit_code != 0
    assert "existing settings.json is unreadable" in forced.output
    assert not (root / "Notes" / "_cao").exists()
    assert fake.saved is None


def test_vault_init_refuses_managed_path_that_is_a_file(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    (root / "Notes").mkdir(parents=True)
    (root / "Notes" / "_cao").write_text("not a folder")

    result = CliRunner().invoke(memory, _init_args(root))

    assert result.exit_code != 0
    assert "exists and is not a directory" in result.output
    assert fake.saved is None


def test_vault_init_reports_save_failure(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings(save_error=OSError("disk full"))
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    (root / "Notes").mkdir(parents=True)

    result = CliRunner().invoke(memory, _init_args(root))

    assert result.exit_code != 0
    assert "could not save vault configuration: disk full" in result.output


def test_vault_init_warns_when_env_disables_vault(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings(enabled=False)
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    (root / "Notes").mkdir(parents=True)

    result = CliRunner().invoke(memory, _init_args(root))

    assert result.exit_code == 0, result.output
    assert "CAO_MEMORY_VAULT_ENABLED disables the vault" in result.output


def test_vault_init_refuses_missing_mapping_folder(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    root.mkdir()

    result = CliRunner().invoke(memory, _init_args(root))

    assert result.exit_code != 0
    assert "--map folder 'Notes' does not exist" in result.output
    assert not (root / "Notes").exists()
    assert fake.saved is None


def test_vault_init_rejects_missing_project_dir(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    (root / "Projects" / "cao").mkdir(parents=True)

    result = CliRunner().invoke(
        memory,
        [
            "vault",
            "init",
            str(root),
            "--map",
            "Projects/cao:project",
            "--managed",
            "Projects/cao/_cao",
            "--project-dir",
            str(tmp_path / "no-such-repo"),
        ],
    )

    assert result.exit_code != 0
    assert "does not exist" in result.output
    assert fake.saved is None


def test_vault_init_map_scope_case_is_consistent(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    (root / "Notes").mkdir(parents=True)
    (root / "Agents" / "reviewer").mkdir(parents=True)

    result = CliRunner().invoke(
        memory,
        [
            "vault",
            "init",
            str(root),
            "--map",
            "Notes:GLOBAL",
            "--map",
            "Agents/reviewer:Agent:reviewer",
            "--managed",
            "Notes/_cao",
        ],
    )

    assert result.exit_code == 0, result.output
    mappings = fake.saved["vaults"][0]["mappings"]
    assert mappings[0]["scope"] == "global"
    assert mappings[1] == {
        "folder": "Agents/reviewer",
        "scope": "agent",
        "writable": False,
        "scope_id": "reviewer",
    }


def test_parse_vault_map_agent_split_with_non_ascii_folder(tmp_path) -> None:
    # 'İ'.lower() is two code points, so an index taken from value.lower()
    # would shift the split by one. VaultConfig rejects non-ASCII folders
    # later; the parser itself must still split at the right place so the
    # error names the real folder.
    from cli_agent_orchestrator.cli.commands.memory import _parse_vault_map

    mapping = _parse_vault_map("Projeler/İş:agent:reviewer", tmp_path)

    assert mapping["folder"] == "Projeler/İş"
    assert mapping["scope"] == "agent"
    assert mapping["scope_id"] == "reviewer"


def test_vault_init_invalid_existing_config_refuses_without_force(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings(invalid=True)
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    (root / "Notes").mkdir(parents=True)

    refused = CliRunner().invoke(memory, _init_args(root))

    assert refused.exit_code != 0
    assert "existing vault configuration is unreadable" in refused.output
    assert "--force" in refused.output
    assert not (root / "Notes" / "_cao").exists()
    assert fake.saved is None

    forced = CliRunner().invoke(memory, _init_args(root, "--force"))

    assert forced.exit_code == 0, forced.output
    assert fake.saved is not None
    assert (root / "Notes" / "_cao").is_dir()
