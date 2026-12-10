"""Read-only database diagnostics and explicit backup retention."""

import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from typing import Any

import click
from click import command, group, option

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients import schema_migrations as migrations
from cli_agent_orchestrator.utils import server_lock


def _backups(path: Path) -> list[dict[str, Any]]:
    directory = path.parent / "backups"
    if not directory.is_dir() or directory.is_symlink():
        return []
    entries = []
    with os.scandir(directory) as iterator:
        for entry in iterator:
            if entry.is_file(follow_symlinks=False):
                stat = entry.stat(follow_symlinks=False)
                entries.append(
                    {
                        "path": str(directory / entry.name),
                        "size": stat.st_size,
                        "mtime_ns": stat.st_mtime_ns,
                    }
                )
    return sorted(entries, key=lambda item: (item["mtime_ns"], item["path"]), reverse=True)


def _records(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (migrations.RECORD_TABLE,)
    ).fetchone():
        return []
    columns = ("version", "name", "state", "cao_version", "started_at", "applied_at", "backup_path")
    return [
        dict(zip(columns, row))
        for row in connection.execute(
            "SELECT version, name, state, cao_version, started_at, applied_at, backup_path "
            "FROM cao_schema_migrations ORDER BY version"
        )
    ]


def _protected(connection: sqlite3.Connection) -> set[str]:
    protected = {
        row["backup_path"]
        for row in _records(connection)
        if row["state"] == "started" and row["backup_path"]
    }
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cao_schema_migration_backups'"
    ).fetchone():
        protected.update(
            row[0]
            for row in connection.execute("SELECT backup_path FROM cao_schema_migration_backups")
            if row[0]
        )
    return protected


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


@group()
def db() -> None:
    """Inspect database status and manage backups."""


@command()
@option("--json", "as_json", is_flag=True, help="Print the documented JSON status object.")
def status(as_json: bool) -> None:
    """Inspect the database without creating, locking or migrating it."""
    path = constants.DATABASE_FILE
    holder = server_lock.read_holder(server_lock.SERVER_LOCK_FILE)
    server = (
        {
            "pid": holder.pid,
            "port": holder.port,
            "started_at": holder.started_at,
            "version": holder.version,
        }
        if holder
        else None
    )
    lock = path.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    try:
        lock_text = lock.read_text(encoding="ascii", errors="replace").strip() or None
    except OSError:
        lock_text = None
    data: dict[str, Any] = {
        "path": str(path),
        "classification": "no database yet",
        "records": [],
        "head": migrations.HEAD,
        "pending": [],
        "server_lock_holder": server,
        "migration_lock_holder": lock_text,
        "backups": _backups(path),
    }
    if path.is_file():
        try:
            with closing(_read_only(path)) as connection:
                data["records"] = _records(connection)
                try:
                    current, fresh, _ = migrations._classify_safe(connection, path)
                    data["classification"] = (
                        "fresh" if fresh else "legacy" if not data["records"] else f"v{current}"
                    )
                    data["pending"] = [
                        {"version": step.version, "name": step.name}
                        for step in migrations.MIGRATIONS
                        if step.version > current
                    ]
                except migrations.SchemaTooNewError:
                    data["classification"] = "too new"
                except migrations.UnrecognisedSchemaError:
                    data["classification"] = "foreign"
                except migrations.MigrationInterruptedError:
                    data["classification"] = "interrupted (not rerunnable: restore from the backup)"
                steps_by_version = {step.version: step for step in migrations.MIGRATIONS}
                started = [
                    steps_by_version[row["version"]]
                    for row in data["records"]
                    if row["state"] == "started" and row["version"] in steps_by_version
                ]
                if started and data["classification"] not in ("too new", "foreign"):
                    data["classification"] = (
                        "interrupted (rerunnable: the next start re-runs it)"
                        if all(step.rerunnable for step in started)
                        else "interrupted (not rerunnable: restore from the backup)"
                    )
                    data["pending"] = [
                        {"version": step.version, "name": step.name}
                        for step in migrations.MIGRATIONS
                        if step.version
                        > max(
                            (
                                row["version"]
                                for row in data["records"]
                                if row["state"] == "applied"
                            ),
                            default=0,
                        )
                    ]
        except (sqlite3.DatabaseError, OSError, migrations.SchemaError) as error:
            raise click.ClickException(str(error)) from error
    if as_json:
        click.echo(json.dumps(data, sort_keys=True))
    else:
        click.echo(f"Database: {path} — {data['classification']}")
        click.echo(f"Schema HEAD: {data['head']}; pending: {data['pending']}")
        click.echo(f"Migration lock: {lock_text or 'none'}; server: {server or 'none'}")
        for row in data["records"]:
            click.echo(
                f"  v{row['version']} {row['name']} {row['state']} ({row['cao_version']}) "
                f"started {row['started_at']}, applied {row['applied_at']}, backup {row['backup_path']}"
            )
        for item in data["backups"]:
            click.echo(f"  {item['path']} ({item['size']} bytes)")


@command()
@option("--keep", type=int, help="Retain the newest N backups (minimum 1).")
@option("--apply", is_flag=True, help="Delete eligible backups; otherwise only preview.")
def backups(keep: int | None, apply: bool) -> None:
    """List backups; optionally preview or apply explicit retention."""
    if keep is not None and keep < 1:
        raise click.BadParameter("must be at least 1", param_hint="--keep")
    if apply and keep is None:
        raise click.UsageError("--apply requires --keep N")
    path = constants.DATABASE_FILE
    if keep is None or not apply:
        _manage_backups(path, keep, False)
    else:
        try:
            with migrations._migration_lock(path):
                _manage_backups(path, keep, True)
        except (OSError, sqlite3.DatabaseError, migrations.SchemaError) as error:
            raise click.ClickException(str(error)) from error


def _manage_backups(path: Path, keep: int | None, apply: bool) -> None:
    entries = _backups(path)
    protected: set[str] = set()
    if path.is_file():
        try:
            with closing(_read_only(path)) as connection:
                protected = _protected(connection)
        except (OSError, sqlite3.DatabaseError) as error:
            raise click.ClickException(f"Cannot inspect backup references: {error}") from error
    directory = path.parent / "backups"
    for index, entry in enumerate(entries):
        candidate = Path(entry["path"])
        action = "keep"
        if keep is not None and index >= keep and str(candidate) not in protected:
            action = "delete" if apply else "would delete"
            if apply:
                descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    file_descriptor = os.open(
                        candidate.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=descriptor
                    )
                    try:
                        file_stat = os.fstat(file_descriptor)
                        current = os.stat(candidate.name, dir_fd=descriptor, follow_symlinks=False)
                        if (
                            not stat.S_ISREG(current.st_mode)
                            or (current.st_dev, current.st_ino)
                            != (file_stat.st_dev, file_stat.st_ino)
                            or file_stat.st_mtime_ns != entry["mtime_ns"]
                            or file_stat.st_size != entry["size"]
                        ):
                            raise click.ClickException(
                                f"Backup changed during inspection: {candidate}"
                            )
                    finally:
                        os.close(file_descriptor)
                    os.unlink(candidate.name, dir_fd=descriptor)
                finally:
                    os.close(descriptor)
        click.echo(f"{action}: {candidate} ({entry['size']} bytes)")


db.add_command(status)
db.add_command(backups)
