import ast
from collections import Counter
from pathlib import Path

import pytest

ALLOWED = {
    "clients/schema_migrations.py",
    # Opens only its own staging snapshot copies; `cao memory dream` checks the
    # live database's schema before it runs.
    "services/memory_dream.py",
}

DATABASE_MIGRATORS = {
    "_migrate_add_handoff_results",
    "_migrate_decision_records_target_kind",
    "_migrate_decision_records_provider_route",
    "_migrate_decision_records_match",
    "_migrate_project_aliases_schema",
    "_migrate_memory_indexes",
    "_migrate_memory_source_kind",
    "_migrate_add_access_count",
    "_migrate_add_last_compiled_at",
    "_migrate_add_related_keys",
    "_migrate_memory_relationships",
    "_migrate_workflow_plan_approval",
    "_migrate_memory_scope_null_uniqueness",
    "_migrate_vault_exclusions",
    "_migrate_vault_migration_receipts",
    "_migrate_vault_key_provenance",
    "_migrate_workflow_index",
    "_migrate_workflow_run",
    "_migrate_workflow_run_step",
    "_migrate_workflow_outcome_indexes",
    "_migrate_workflow_run_event",
    "_migrate_workflow_run_seq",
    "_migrate_workflow_run_indexes",
    "_migrate_terminals_schema",
    "_migrate_workflow_plan_request",
    "_migrate_delivery_failure_columns",
    "_migrate_ephemeral_memory_family",
    "_migrate_add_spawn_edges",
    "_migrate_memory_receipts",
    "_migrate_needs_you_record",
}
LAZY_MIGRATORS = {
    ("services/workflow_journal.py", "_connect", "_migrate_workflow_run"),
    ("services/workflow_journal.py", "_connect", "_migrate_workflow_run_step"),
    ("services/workflow_journal.py", "_connect_event", "_migrate_workflow_run_event"),
    ("services/workflow_journal.py", "_connect_event", "_migrate_workflow_run_seq"),
    ("services/workflow_journal.py", "delete_run", "_migrate_workflow_run"),
    ("services/workflow_journal.py", "delete_run", "_migrate_workflow_run_step"),
    ("services/approval_store.py", "_connect", "_migrate_workflow_plan_approval"),
    ("services/plan_requests.py", "_connect", "_migrate_workflow_plan_approval"),
    ("services/plan_requests.py", "_connect", "_migrate_workflow_plan_request"),
    ("services/task_service.py", "migrate", "_migrate_tasks"),
    (
        "services/memory_reconciliation.py",
        "_ensure_null_scope_unique_index",
        "_migrate_memory_scope_null_uniqueness",
    ),
}
# Openings checked with ``require_writable`` on the next statement. The receipt writer
# opens its own connection so its lock waits stay under its own control.
CHECKED_OPENINGS = {("services/memory_usage_receipt.py", "_transaction")}
READ_ONLY_DIAGNOSTICS = {
    ("cli/commands/db.py", "_read_only"): {"uri": True},
    # Status must report even when the schema history forbids runtime writes.
    ("decisions/store.py", "read_decider_status"): {"uri": True, "isolation_level": None},
}
ENGINE_FACTORIES = {"create_engine", "create_async_engine", "engine_from_config"}


def _imports(tree: ast.AST) -> dict[str, str]:
    resolved = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {
                    "sqlite3",
                    "sqlite3.dbapi2",
                    "sqlalchemy",
                    "importlib",
                } or alias.name.startswith("sqlalchemy."):
                    bound = alias.asname or alias.name.split(".")[0]
                    resolved[bound] = alias.name if alias.asname else alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            for alias in node.names:
                resolved[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return resolved


def _resolve(node: ast.AST, imports: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return imports.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{_resolve(node.value, imports)}.{node.attr}"
    return ""


def _unguarded_openings(source: str, filename: str) -> list[str]:
    if filename in ALLOWED:
        return []
    tree = ast.parse(source)
    imports = _imports(tree)
    allowed_calls = Counter()
    findings = []

    class Scanner(ast.NodeVisitor):
        function = "<module>"

        def visit_FunctionDef(self, node):
            old_function = self.function
            self.function = node.name
            self.generic_visit(node)
            self.function = old_function

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            name = _resolve(node.func, imports)
            is_sqlite = name in {
                "sqlite3.connect",
                "sqlite3.Connection",
                "sqlite3.dbapi2.connect",
                "sqlite3.dbapi2.Connection",
            }
            is_engine = name.split(".")[-1] in ENGINE_FACTORIES and (
                name in ENGINE_FACTORIES or name.startswith("sqlalchemy.")
            )
            is_getattr = (
                name == "getattr"
                and node.args
                and _resolve(node.args[0], imports) in {"sqlite3", "sqlite3.dbapi2"}
            )
            is_importlib = (
                name == "importlib.import_module"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value in {"sqlite3", "sqlite3.dbapi2"}
            )
            migrator = name.split(".")[-1] if name.split(".")[-1].startswith("_migrate_") else None
            if is_sqlite or is_engine:
                database_key = (self.function, name)
                expected_keywords = READ_ONLY_DIAGNOSTICS.get((filename, self.function))
                read_only_diagnostic = (
                    expected_keywords is not None
                    and name == "sqlite3.connect"
                    and len(node.args) == 1
                    and isinstance(node.args[0], ast.BinOp)
                    and isinstance(node.args[0].op, ast.Add)
                    and isinstance(node.args[0].right, ast.Constant)
                    and node.args[0].right.value == "?mode=ro"
                    and len(node.keywords) == len(expected_keywords)
                    and all(
                        keyword.arg in expected_keywords
                        and isinstance(keyword.value, ast.Constant)
                        and keyword.value.value is expected_keywords[keyword.arg]
                        for keyword in node.keywords
                    )
                )
                # An in-memory database is never the CAO database.
                in_memory = (
                    name == "sqlite3.connect"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value == ":memory:"
                )
                checked_opening = (
                    (filename, self.function) in CHECKED_OPENINGS
                    and name == "sqlite3.connect"
                    and allowed_calls[database_key] == 0
                )
                allowed_database_call = (
                    read_only_diagnostic
                    or in_memory
                    or checked_opening
                    or (
                        filename == "clients/database.py"
                        and (
                            name == "sqlite3.connect"
                            and self.function in DATABASE_MIGRATORS
                            or name == "sqlalchemy.create_engine"
                            and self.function == "<module>"
                        )
                        and allowed_calls[database_key] == 0
                    )
                )
                allowed_calls[database_key] += 1
                if not allowed_database_call:
                    findings.append(f"{filename}:{node.lineno}")
            elif is_getattr or is_importlib:
                findings.append(f"{filename}:{node.lineno}")
            if migrator and filename != "clients/database.py":
                lazy_key = (filename, self.function, migrator)
                if lazy_key not in LAZY_MIGRATORS or allowed_calls[lazy_key]:
                    findings.append(f"{filename}:{node.lineno}")
                allowed_calls[lazy_key] += 1
            self.generic_visit(node)

    Scanner().visit(tree)
    return sorted(set(findings))


def test_all_database_openings_are_guarded():
    root = Path(__file__).resolve().parents[1] / "src" / "cli_agent_orchestrator"
    openings = [
        opening
        for path in root.rglob("*.py")
        for opening in _unguarded_openings(path.read_text(), str(path.relative_to(root)))
    ]
    assert openings == []


def test_tripwire_detects_bare_writer():
    assert _unguarded_openings("import sqlite3\nsqlite3.connect('db')", "services/new_writer.py")


@pytest.mark.parametrize(
    "source",
    [
        "import sqlite3 as sq\nsq.connect('db')",
        "from sqlite3 import connect\nconnect('db')",
        "from sqlite3 import connect as c\nc('db')",
        "from sqlite3 import Connection\nConnection('db')",
        "import sqlite3 as sq\ngetattr(sq, 'connect')('db')",
        "import sqlite3.dbapi2 as dbapi\ndbapi.connect('db')",
        "import importlib\nimportlib.import_module('sqlite3').connect('db')",
        "import sqlalchemy\nsqlalchemy.create_engine('sqlite:///db')",
        "from sqlalchemy import create_engine as ce\nce('sqlite:///db')",
        "from sqlalchemy.ext.asyncio import create_async_engine as cae\ncae('sqlite:///db')",
        "from sqlalchemy import engine_from_config as efc\nefc({})",
        "create_async_engine('sqlite:///db')",
        "engine_from_config({})",
        "from cli_agent_orchestrator.clients.database import _migrate_workflow_run\n"
        "_migrate_workflow_run()",
    ],
)
def test_tripwire_catches_indirect_writer_forms(source):
    assert _unguarded_openings(source, "services/new_writer.py")


def test_database_exemption_does_not_hide_new_writer():
    source = "def unguarded():\n    import sqlite3\n    sqlite3.connect('db')\n"
    assert _unguarded_openings(source, "clients/database.py")


def test_read_only_diagnostic_exemption_does_not_hide_writers():
    source = (
        "import sqlite3\n"
        "def _read_only(path):\n"
        "    sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)\n"
        "    sqlite3.connect(path)\n"
    )
    assert _unguarded_openings(source, "cli/commands/db.py") == ["cli/commands/db.py:4"]
    assert _unguarded_openings(
        "import sqlite3\ndef _read_only(path):\n"
        "    sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True)\n",
        "cli/commands/db.py",
    )


def test_unrelated_connect_is_not_flagged():
    assert _unguarded_openings("import socket\nsocket.connect('host')", "services/x.py") == []
