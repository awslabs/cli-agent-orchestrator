"""Read-only database diagnostics and explicit backup retention."""

import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from datetime import datetime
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
    staging = {file.name for file in migrations.backup_staging_paths(path)}
    pattern = re.compile(rf"{re.escape(path.stem)}\.v\d+-to-v\d+\.(\d{{8}}T\d{{12}}Z)\.db")
    with os.scandir(directory) as iterator:
        for entry in iterator:
            if entry.name in staging:
                continue
            regular = entry.is_file(follow_symlinks=False)
            if regular or entry.is_symlink():
                file_stat = entry.stat(follow_symlinks=False)
                match = pattern.fullmatch(entry.name) if regular else None
                if match:
                    try:
                        datetime.strptime(match.group(1), "%Y%m%dT%H%M%S%fZ")
                    except ValueError:
                        match = None
                entries.append(
                    {
                        "path": str(directory / entry.name),
                        "size": file_stat.st_size,
                        "mtime_ns": file_stat.st_mtime_ns,
                        "_identity": (file_stat.st_dev, file_stat.st_ino),
                        "snapshot": match is not None,
                        "timestamp": match.group(1) if match else None,
                    }
                )
    return sorted(
        entries,
        key=lambda item: (
            item["snapshot"],
            item["timestamp"] or "",
            item["mtime_ns"],
            item["path"],
        ),
        reverse=True,
    )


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
        Path(row["backup_path"]).name
        for row in _records(connection)
        if row["state"] == "started" and row["backup_path"]
    }
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cao_schema_migration_backups'"
    ).fetchone():
        protected.update(
            Path(row[0]).name
            for row in connection.execute("SELECT backup_path FROM cao_schema_migration_backups")
            if row[0]
        )
    return protected


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _pid_alive(pid: int | None) -> bool | None:
    if pid is None or pid < 1:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OverflowError, ValueError):
        return None
    except OSError:
        return False
    return True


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
    lock_pid = re.match(r"pid ([0-9]{1,20}), phase ", lock_text or "")
    try:
        backup_entries = _backups(path)
        backup_error = None
    except OSError as error:
        backup_entries = []
        backup_error = str(error)
    data: dict[str, Any] = {
        "path": str(path),
        "classification": "no database yet",
        "records": [],
        "head": migrations.HEAD,
        "pending": [{"version": step.version, "name": step.name} for step in migrations.MIGRATIONS],
        "server_lock_holder": server,
        "server_lock_alive": _pid_alive(holder.pid if holder else None),
        "migration_lock_holder": lock_text,
        "migration_lock_alive": _pid_alive(int(lock_pid.group(1)) if lock_pid else None),
        "backups": [
            {key: value for key, value in entry.items() if key != "_identity"}
            for entry in backup_entries
        ],
        "error": None,
    }
    if path.is_file():
        try:
            with closing(_read_only(path)) as connection:
                classification_succeeded = False
                try:
                    current, fresh, _ = migrations._classify_safe(connection, path)
                    classification_succeeded = True
                    data["classification"] = (
                        "fresh" if fresh else "legacy" if current == 0 else f"v{current}"
                    )
                    data["pending"] = [
                        {"version": step.version, "name": step.name}
                        for step in migrations.MIGRATIONS
                        if step.version > current
                    ]
                except migrations.SchemaTooNewError as error:
                    data["classification"] = "too new"
                    data["error"] = str(error)
                    data["pending"] = []
                except migrations.UnrecognisedSchemaError as error:
                    data["classification"] = "foreign"
                    data["error"] = str(error)
                    data["pending"] = []
                except migrations.MigrationInterruptedError as error:
                    data["classification"] = "interrupted (not rerunnable: restore from the backup)"
                    data["error"] = str(error)
                except migrations.SchemaError as error:
                    data["classification"] = "unreadable"
                    data["error"] = str(error)
                    data["pending"] = []
                try:
                    data["records"] = _records(connection)
                except sqlite3.DatabaseError as error:
                    if classification_succeeded:
                        schema_error = migrations._schema_read_error(error, path)
                        data["classification"] = (
                            "unreadable"
                            if isinstance(schema_error, migrations.SchemaRetryableError)
                            else "foreign"
                        )
                        data["error"] = str(schema_error)
                    data["pending"] = []
                    data["error"] = data["error"] or str(error)
                steps_by_version = {step.version: step for step in migrations.MIGRATIONS}
                started = [
                    steps_by_version[row["version"]]
                    for row in data["records"]
                    if row["state"] == "started" and row["version"] in steps_by_version
                ]
                if started and data["classification"] not in ("too new", "foreign", "unreadable"):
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
            data["classification"] = "unreadable"
            data["error"] = str(error)
            data["pending"] = []
    if backup_error:
        data["error"] = (
            f"{data['error']}; backup listing: {backup_error}"
            if data["error"]
            else f"Backup listing: {backup_error}"
        )
    if as_json:
        click.echo(json.dumps(data, sort_keys=True))
    else:
        click.echo(f"Database: {path} — {data['classification']}")
        if data["error"]:
            click.echo(f"Diagnostic: {data['error']}")
        pending = ", ".join(f"v{step['version']} {step['name']}" for step in data["pending"])
        click.echo(f"Schema HEAD: {data['head']}; pending: {pending or 'none'}")
        server_text = (
            f"pid {holder.pid}, port {holder.port}, version {holder.version}" if holder else "none"
        )
        click.echo(
            f"Migration lock (last recorded): {lock_text or 'none'}; pid alive: {data['migration_lock_alive']}"
        )
        click.echo(
            f"Server lock (last recorded): {server_text}; pid alive: {data['server_lock_alive']}"
        )
        for row in data["records"]:
            click.echo(
                f"  v{row['version']} {row['name']} {row['state']} ({row['cao_version']}) "
                f"started {row['started_at']}, applied {row['applied_at']}, backup {row['backup_path']}"
            )
        for item in data["backups"]:
            click.echo(
                f"  {'snapshot' if item['snapshot'] else 'not a snapshot'}: {item['path']} ({item['size']} bytes)"
            )


@command()
@option("--keep", type=int, help="Retain the newest N backups (minimum 1).")
@option(
    "--apply",
    is_flag=True,
    help="Delete eligible backups immediately without a confirmation prompt; otherwise only preview.",
)
def backups(keep: int | None, apply: bool) -> None:
    """List backups; optionally preview or apply explicit retention.

    --apply acts immediately; there is no confirmation prompt.
    """
    if keep is not None and keep < 1:
        raise click.BadParameter("must be at least 1", param_hint="--keep")
    if apply and keep is None:
        raise click.UsageError("--apply requires --keep N")
    path = constants.DATABASE_FILE
    if keep is not None and not path.is_file():
        raise click.ClickException(
            f"Database missing at {path}; restore it before applying backup retention"
        )
    try:
        if keep is None or not apply:
            _manage_backups(path, keep, False)
        else:
            with migrations._migration_lock(path):
                _manage_backups(path, keep, True)
    except (OSError, sqlite3.DatabaseError, migrations.SchemaError) as error:
        raise click.ClickException(str(error)) from error


def _manage_backups(path: Path, keep: int | None, apply: bool) -> None:
    if apply and not path.is_file():
        raise click.ClickException(
            f"Database missing at {path}; restore it before applying backup retention"
        )
    entries = _backups(path)
    if not entries:
        click.echo("no backups")
        return
    protected: set[str] = set()
    if (
        keep is not None
        and (apply or path.is_file())
        and any(entry["snapshot"] for entry in entries)
    ):
        try:
            with closing(_read_only(path)) as connection:
                if (
                    not connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (migrations.RECORD_TABLE,),
                    ).fetchone()
                    or not connection.execute(
                        "SELECT 1 FROM cao_schema_migrations LIMIT 1"
                    ).fetchone()
                ):
                    raise click.ClickException(
                        "Cannot apply backup retention without database migration records"
                    )
                protected = _protected(connection)
        except (OSError, sqlite3.DatabaseError) as error:
            raise click.ClickException(f"Cannot inspect backup references: {error}") from error
    directory = path.parent / "backups"
    snapshot_index = 0
    for entry in entries:
        candidate = Path(entry["path"])
        if not entry["snapshot"]:
            click.echo(f"ignored (not a snapshot): {candidate} ({entry['size']} bytes)")
            continue
        action = "keep"
        if keep is not None and snapshot_index >= keep and candidate.name not in protected:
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
                            or (file_stat.st_dev, file_stat.st_ino) != entry["_identity"]
                            or file_stat.st_mtime_ns != entry["mtime_ns"]
                            or file_stat.st_size != entry["size"]
                        ):
                            raise click.ClickException(
                                f"Backup changed during inspection: {candidate}"
                            )
                        os.unlink(candidate.name, dir_fd=descriptor)
                    finally:
                        os.close(file_descriptor)
                finally:
                    os.close(descriptor)
        click.echo(f"{action}: {candidate} ({entry['size']} bytes)")
        snapshot_index += 1


db.add_command(status)
db.add_command(backups)
