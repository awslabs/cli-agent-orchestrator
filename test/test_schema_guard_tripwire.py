import ast
from pathlib import Path

ALLOWED = {
    "clients/database.py",
    "clients/schema_migrations.py",
    "decisions/store.py",
}


def _unguarded_openings(source: str, filename: str) -> list[str]:
    if filename in ALLOWED:
        return []
    tree = ast.parse(source)
    return [
        f"{filename}:{node.lineno}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            isinstance(node.func, ast.Name)
            and node.func.id == "create_engine"
            or isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "sqlite3"
            and node.func.attr == "connect"
        )
    ]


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
