"""The schema version check for a database that a newer CAO upgraded.

This module opens no database and imports no client. So every module that holds a
connection can use it, also one that the MCP server imports.
"""

from typing import Any, Callable

import click

# The newest ``cao_schema_migrations`` version this release can use. Version 1 is the
# plain 2.x schema; version 2 (CAO 3.0) has columns that the steps in init_db() drop.
KNOWN_SCHEMA_VERSION = 1


class NewerDatabaseError(click.ClickException):
    """A newer CAO upgraded the database. Click prints it as one sentence."""


def refuse_newer_schema(execute: Callable[[str], Any]) -> None:
    """Raise if ``execute``, a method of an open connection, reads a newer schema version."""
    marker = "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cao_schema_migrations'"
    if execute(marker).fetchone() is None:
        return
    version = execute("SELECT max(version) FROM cao_schema_migrations").fetchone()[0] or 0
    if version > KNOWN_SCHEMA_VERSION:
        raise NewerDatabaseError(
            f"This database was upgraded by a newer CAO (schema version {version}). Install that "
            "CAO version again, or restore the backup from before the upgrade: "
            "https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/updating.md"
            "#go-back-after-upgrading-to-version-2"
        )
