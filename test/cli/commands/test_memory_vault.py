"""CLI boundary tests for the local-only vault maintenance commands."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from click.testing import CliRunner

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


class _FakeVaultSettings:
    """Stand-in for settings_service vault reads/writes during init."""

    def __init__(self, existing_vaults=()):
        self.existing_vaults = list(existing_vaults)
        self.saved = None

    def get_vault_config(self, *, canonicalize=True):
        vaults = self.existing_vaults
        if self.saved is not None:
            vaults = [SimpleNamespace(id=self.saved["vaults"][0]["id"])]
        return SimpleNamespace(enabled=bool(vaults), vaults=vaults)

    def set_memory_setting(self, key, value):
        assert key == "vault"
        self.saved = value
        return {"vault": value}


def _install_fake_settings(monkeypatch, fake):
    from cli_agent_orchestrator.services import memory_service, settings_service

    monkeypatch.setattr(settings_service, "get_vault_config", fake.get_vault_config)
    monkeypatch.setattr(settings_service, "set_memory_setting", fake.set_memory_setting)
    monkeypatch.setattr(
        memory_service, "resolve_project_id", lambda cwd: f"project-from-{cwd.name}"
    )


def test_vault_init_builds_object_and_creates_managed_folder(monkeypatch, tmp_path) -> None:
    fake = _FakeVaultSettings()
    _install_fake_settings(monkeypatch, fake)
    root = tmp_path / "vault"
    (root / "Notes").mkdir(parents=True)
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
    root.mkdir()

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
    root.mkdir()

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
