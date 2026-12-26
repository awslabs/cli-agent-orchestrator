"""Generate DDL-only fixtures with the actual released database initializers."""

import json
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

ROOT = Path(__file__).resolve().parents[3]
SCRATCH = Path.home() / ".cache/cao-scratch/cao3-775-gen"
TAGS = ("v2.4.1", "v2.5.0", "v2.5.1", "v2.5.2", "v2.5.4", "v2.5.5", "v2.6.0", "v2.7.0")
BETA_COMMIT = "5783bdef765b9e27fc6886a592d4d3742f073a33"
PYTHON = ROOT / ".venv/bin/python"
INIT = "from cli_agent_orchestrator.clients.database import init_db; init_db()"
# Run the same schema initializers as the server with all backlog components enabled.
INIT_BACKLOG = """
from cli_agent_orchestrator.constants import DATABASE_FILE
from cli_agent_orchestrator.services.backlog.migration import migrate, migrate_attempts, migrate_wakes
migrate(DATABASE_FILE)
migrate_attempts(DATABASE_FILE)
migrate_wakes(DATABASE_FILE)
"""


def generate() -> None:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="homes-", dir=SCRATCH) as temporary_homes:
        _generate(Path(temporary_homes))


def _generate(homes: Path) -> None:
    chain = homes / "chain"
    for tag in (*TAGS, "3.0-beta1"):
        ref = BETA_COMMIT if tag == "3.0-beta1" else tag
        commit = subprocess.check_output(
            ("git", "-C", str(ROOT), "rev-parse", ref), text=True
        ).strip()
        checkout = SCRATCH / tag
        subprocess.run(
            ("git", "-C", str(ROOT), "worktree", "add", "--detach", str(checkout), commit),
            check=True,
        )
        try:
            home = homes / tag
            enabled = tag in {"v2.7.0", "3.0-beta1"}
            initialize(checkout, home, enabled=enabled)
            write_ddl(tag, commit, home / "db/cli-agent-orchestrator.db")
            if tag == "v2.7.0":
                default = homes / "v2.7.0-default"
                initialize(checkout, default)
                write_ddl(default.name, commit, default / "db/cli-agent-orchestrator.db")
            if tag in TAGS:
                initialize(checkout, chain)
            if tag in {"v2.5.5", "v2.7.0"}:
                write_ddl(f"v2.4.1-to-{tag}", commit, chain / "db/cli-agent-orchestrator.db")
        finally:
            subprocess.run(
                ("git", "-C", str(ROOT), "worktree", "remove", "--force", str(checkout)),
                check=True,
            )


def initialize(checkout: Path, home: Path, *, enabled: bool = False) -> None:
    home.mkdir(exist_ok=True)
    scratch_home = home.parent / "isolated-home"
    scratch_home.mkdir(exist_ok=True)
    if enabled:
        (home / "settings.json").write_text(
            json.dumps({"memory": {"entities": {"enabled": True}}}),
            encoding="utf-8",
        )
    subprocess.run(
        (str(PYTHON), "-c", INIT + ("\n" + INIT_BACKLOG if enabled else "")),
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(scratch_home),
            "CAO_HOME_DIR": str(home),
            "CAO_API_PORT": "1",
            "CAO_TUI_AUTOBUILD": "0",
            "PYTHONPATH": str(checkout / "src"),
        },
        check=True,
    )


def write_ddl(name: str, commit: str, db: Path) -> None:
    with closing_transaction(sqlite3.connect(db)) as connection:
        rows = connection.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, name"
        ).fetchall()
    output = Path(__file__).parent / f"{name}.sql"
    statements = (
        "\n".join(line.rstrip() for line in row[0].rstrip("; ").splitlines()) + ";" for row in rows
    )
    output.write_text(
        f"-- Schema from {name}, commit {commit}; DDL only, no rows.\n"
        + "\n\n".join(statements)
        + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    generate()
