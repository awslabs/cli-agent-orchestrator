"""Tables and paths where CAO stores data have a line in ``data_stores.md``: whose data is it?

The test is a reminder for whoever adds a table, not a proof that the list is complete. It finds
tables in two ways:

* **A plain start.** ``init_db`` runs on an empty private database. This sees every table of a
  default installation, however it was made.
* **The source**, for tables that exist only once a feature is switched on. In that database the
  test runs the strings in ``src/`` that start with ``CREATE TABLE``, ``DROP TABLE`` or
  ``ALTER TABLE ... RENAME TO``, then looks at the tables. Models (``__tablename__``) and
  ``Table("name", metadata)`` are added by name. A name can come from a constant. If SQLite refuses
  a ``CREATE`` or a rename, the test fails and says where; ``REFUSED`` is for the ones that are fine.
  A name that the test can't read has to be written out or kept in a constant.

Limits, for tables that a plain start doesn't make:

* ``"CREATE " + "TABLE ..."``, SQL in a file that isn't Python, and a computed name in a model or in
  ``Table`` aren't seen.
* A statement ends at every semicolon, so one inside a quoted default gets the statement refused.
* A complete statement that is only an example in a log or help text can count as a table.

Files and folders are checked less; ``data_stores.md`` says how.
"""

import ast
import importlib
import re
import sqlite3
from functools import lru_cache
from pathlib import Path
from test._support import src_ast
from types import SimpleNamespace
from typing import Iterator, NamedTuple

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

LIST = Path(__file__).with_name("data_stores.md")
ANSWERS = {"yes", "no", "not decided"}
OWNERS = {"own", "none", "not decided"}
#: SQL in ``src/`` that SQLite refuses here although it is fine: ``{"file: SQL": ("table", "why")}``.
#: Copy "file: SQL" from the failure message, and write "" if the SQL makes no lasting table.
REFUSED: dict[str, tuple[str, str]] = {
    "src/cli_agent_orchestrator/clients/schema_migrations.py: CREATE TABLE computed_name_1 computed_name_3": (
        "",
        "The caller supplies the definition for a staging table used only inside a rebuild.",
    ),
    "src/cli_agent_orchestrator/clients/schema_migrations.py: ALTER TABLE computed_name_1 RENAME TO computed_name_3": (
        "",
        "The staging table takes the original table's name in the same transaction.",
    ),
    "src/cli_agent_orchestrator/clients/schema_migrations.py: "
    "CREATE TEMP TABLE temp._cao_owner_snapshot AS SELECT computed_name_3 FROM comput": (
        "",
        "The ownership migrations check old values against a shared temporary snapshot.",
    ),
}
# The start of a statement that makes, drops (group 1) or alters a table, after any comments.
_TABLE_STATEMENT = re.compile(
    r"\s*(?:(?:--[^\n]*\n|/\*[^*]*\*+(?:[^/*][^*]*\*+)*/)\s*)*"
    r"(?:((?:CREATE|DROP)\s+(?:\w+\s+)?TABLE)|ALTER\s+TABLE)\b",
    re.I,
)
_RENAMES = re.compile(r"\bRENAME\s+TO\b", re.I)


class Line(NamedTuple):
    store: str
    organisation: str
    owner: str
    key_changes: str
    named_by: str  # files and folders only
    reason: str


@lru_cache(maxsize=None)
def _read_list(heading: str) -> tuple[Line, ...]:
    """The lines of the Markdown table under ``heading``."""
    section = LIST.read_text(encoding="utf-8").split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]
    lines = []
    for row in [line for line in section.splitlines() if line.startswith("|")][2:]:
        cells = [cell.strip().replace("`", "") for cell in row.strip().strip("|").split("|")]
        if heading == "Tables":
            cells.insert(4, "")
        assert len(cells) == len(Line._fields), f"Wrong number of columns in {LIST.name}: {row}"
        lines.append(Line(*cells))
    return tuple(lines)


def _sql_in(where: str, tree: ast.Module, names: dict[str, str | None]) -> list[tuple]:
    """The SQL in a module, in order, as ``(file:line, function or constant it is in, SQL)``."""
    found = []
    table = {"Table"}

    def name_of(node):
        return getattr(node, "id", getattr(node, "attr", ""))

    def text(node):
        return str(node.value) if isinstance(node, ast.Constant) else names.get(name_of(node))

    def visit(node, script=""):
        sql = model = None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            script = f"{where}:{node.lineno}"
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            target = name_of(node.targets[0] if isinstance(node, ast.Assign) else node.target)
            model = node.value if target == "__tablename__" else None
            script = script or f"{where} {target}"
        elif isinstance(node, ast.Call) and name_of(node.func) in table and len(node.args) > 1:
            model = node.args[0]
        elif isinstance(node, ast.alias) and node.name == "Table":
            table.add(node.asname)
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return  # a docstring
        elif isinstance(node, ast.JoinedStr):
            parts = enumerate(getattr(part, "value", part) for part in node.values)
            sql = "".join(
                p if isinstance(p, str) else text(p) or f"computed_name_{i}" for i, p in parts
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            sql = node.value
        if model is not None and text(model):
            found.append((f"{where}:{node.lineno}", "model", f'CREATE TABLE "{text(model)}" (x)'))
        for statement in (sql or "").split(";"):
            start = _TABLE_STATEMENT.match(statement)
            if start and (start[1] or _RENAMES.search(statement, start.end())):
                found.append((f"{where}:{node.lineno}", script or where, statement))
        for child in ast.iter_child_nodes(node) if sql is None else ():
            visit(child, script)

    visit(tree)
    return found


def _tables_in(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("PRAGMA table_list").fetchall()  # never empty: it lists sqlite_schema
    assert rows, (
        "This test needs SQLite 3.37 or newer, for PRAGMA table_list. "
        f"This Python has SQLite {sqlite3.sqlite_version}."
    )
    return {
        name
        for schema, name, kind, *_ in rows
        if schema == "main" and kind in {"table", "virtual"} and not name.startswith("sqlite_")
    }


def _made_by(modules: dict[str, ast.Module], connection: sqlite3.Connection) -> tuple[dict, dict]:
    """Run the SQL and add the models: ``({table: file:line}, {"file: SQL": line and error})``."""
    own: dict[str, dict[str, str | None]] = {where: {} for where in modules}
    shared: dict[str, str | None] = {}
    for where, tree in modules.items():
        for node in tree.body:
            value = getattr(getattr(node, "value", None), "value", None)
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(value, str):
                target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                name = getattr(target, "id", "")
                own[where][name] = value
                shared[name] = value if shared.get(name, value) == value else None  # ambiguous
    todo = []
    for where, tree in modules.items():
        todo += _sql_in(where, tree, {**shared, **own[where]})
    made, refused = {}, {}
    while todo:  # again and again, because a statement can need a table that comes later
        again, refused = [], {}
        for where, script, sql in todo:
            before = _tables_in(connection)
            try:
                connection.execute(sql)
            except sqlite3.Error as error:
                # Neither hides a table: a DROP that finds none, a CREATE of one that is there.
                if "DROP" not in sql.upper().split() and "already exists" not in str(error):
                    again.append((where, script, sql))
                    file, _, line = where.rpartition(":")
                    refused[f"{file}: {' '.join(sql.split())[:80]}"] = f"line {line}, {error}"
            after = _tables_in(connection)
            made.update({name: (where, script) for name in after - before})
            for name in before - after:
                # Renamed, or a copy that its own script drops. If another script drops a table, it
                # did hold data until then.
                if "RENAME" in sql.upper() or made.get(name, ("", ""))[1] == script:
                    made.pop(name, None)
        if len(again) == len(todo):
            break
        todo = again
    return {name: where for name, (where, _) in made.items()}, refused


@pytest.fixture(scope="module")
def started(tmp_path_factory) -> Iterator[sqlite3.Connection]:
    """An empty private database after a plain start."""
    path = tmp_path_factory.mktemp("stores") / "plain.db"
    engine = create_engine(f"sqlite:///{path}")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(constants, "DATABASE_FILE", path)
        patch.setattr("cli_agent_orchestrator.services.event_store.DATABASE_FILE", path)
        patch.setattr(database, "engine", engine)
        patch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
        database.init_db()
    engine.dispose()
    with closing_transaction(sqlite3.connect(path)) as connection:
        yield connection


def test_the_list_has_the_tables_of_the_code(started):
    root = src_ast.CACHE_ROOT
    files = sorted(root.rglob("*.py"))
    modules = {f"src/{path.relative_to(root)}": src_ast.parse_file(path) for path in files}
    found = dict.fromkeys(_tables_in(started), "plain start")
    made, refused = _made_by(modules, started)
    found.update(made)
    found.update({table: "REFUSED" for table, _ in REFUSED.values() if table})
    unknown = [f"{sql} ({why})" for sql, why in refused.items() if sql not in REFUSED]
    unused = sorted(set(REFUSED) - set(refused))
    assert not unknown and not unused, (
        "SQLite refuses this SQL, so the test can't tell which table it makes: "
        f"{'; '.join(unknown) or 'none'}. Write the table's name out or keep it in a constant. If the "
        "SQL is fine as it is, add it to REFUSED in this file with its table and the reason. Entries "
        f"of REFUSED that aren't needed any more: {'; '.join(unused) or 'none'}."
    )
    listed = {line.store for line in _read_list("Tables")}
    missing = [f"{table} ({found[table]})" for table in sorted(set(found) - listed)]
    gone = sorted(listed - set(found))
    assert not missing and not gone, (
        f"test/{LIST.name} doesn't match the tables in the code. Without a line: "
        f"{', '.join(missing) or 'none'}. With a line, but gone: {', '.join(gone) or 'none'}. "
        "For a new table, copy the line of a similar table and say whose data its rows are; if you "
        'don\'t know, "not decided" and what is open is enough. For a table that is gone or '
        "renamed, delete or correct its line."
    )


A = 'run("CREATE TABLE a (id)")'
REFUSES = "SQLite refuses it"


@pytest.mark.parametrize(
    "sources, tables",
    [
        (['run("CREATE TABLE IF NOT EXISTS " "a (id)")'], {"a"}),
        (['DDL = ("""create table a (id)""", "CREATE INDEX i ON a (id)")\nrun(DDL)'], {"a"}),
        (['DDL = "CREATE TABLE a (id)"', "from x0 import DDL as D\nrun(D)"], {"a"}),
        (['run("CREATE VIRTUAL TABLE a USING fts5(x)")'], {"a"}),
        (['class A(Base):\n    __tablename__ = "a"'], {"a"}),
        (['NAME = "a"\nclass A(Base):\n    __tablename__: str = NAME'], {"a"}),
        (['Table("a", MetaData(), Column("id"))'], {"a"}),
        (['NAME = "a"', 'run(f"CREATE TABLE {x0.NAME} (id)")'], {"a"}),
        (['N = "a"', 'N = "b"', 'run(f"CREATE TABLE {x.N} (id)")'], {"computed_name_1"}),
        (['run("INSERT INTO b VALUES (1); CREATE TABLE a (id);")'], {"a"}),
        (['N: str = "a"\nrun(f"CREATE TABLE {N} (id)")'], {"a"}),
        (['from sqlalchemy import Table as T\nT("a", MetaData())'], {"a"}),
        (['run("CREATE TABLE b AS SELECT id FROM a")', A], {"a", "b"}),
        (['run("ALTER TABLE b RENAME TO c")\nrun("ALTER TABLE a RENAME TO b")', A], {"c"}),
        (['run("CREATE TABLE a (id)")\nrun(\'ALTER TABLE "a" RENAME TO "b c"\')'], {"b c"}),
        (['run("CREATE TABLE a (id)")\ndef reset():\n    run("DROP TABLE a")'], {"a"}),
        (['def f():\n    run("CREATE TABLE a (id)")\n    run("DROP TABLE a")'], set()),
        (['DDL = "CREATE TABLE a (id)"\nRESET = "DROP TABLE a"\nrun(DDL, RESET)'], {"a"}),
        (['def f():\n    run("DROP TABLE a")\n    run("CREATE TABLE a (id)")'], {"a"}),
        (['run("CREATE TABLE a (id); DROP TABLE a;")'], set()),
        (['def f():\n    name = "b"', 'run(f"CREATE TABLE {name} (id)")'], {"computed_name_1"}),
        (['run("CREATE TEMP TABLE a (id); CREATE VIRTUAL TABLE temp.b USING fts5(x)")'], set()),
        (['run("SELECT 1; -- CREATE TABLE a (id)")\n# CREATE TABLE b (id)'], set()),
        (['run("""/* b * c **/ -- d\n /**/ CREATE TABLE a (id)""")'], {"a"}),
        (['run("/* CREATE TABLE a (id) */ SELECT 1")'], set()),
        (['run("' + "/**/" * 5000 + 'SELECT 1")'], set()),  # slow if comments can overlap
        (['def f():\n    "CREATE TABLE a (id)"'], set()),
        (['log("CREATE TABLE a failed")'], REFUSES),
        (['run("CREATE TABLE " + name)'], REFUSES),
        (['run("CREATE TABLE a (id, PRIMARY KEY (b))")'], REFUSES),
        (['run("CREATE TABLE a AS SELECT id FROM gone")'], REFUSES),
    ],
)
def test_reading_tables_from_source(sources, tables):
    modules = {f"x{i}": ast.parse(source) for i, source in enumerate(sources)}
    with closing_transaction(sqlite3.connect(":memory:")) as connection:
        made, refused = _made_by(modules, connection)
    assert (REFUSES if refused and not made else set(made)) == tables


def test_an_old_sqlite_is_named():
    old = SimpleNamespace(execute=lambda sql: SimpleNamespace(fetchall=list))
    with pytest.raises(AssertionError, match="needs SQLite 3.37 or newer"):
        _tables_in(old)


@pytest.fixture(scope="module")
def paths() -> tuple[dict, dict]:
    """Path constants in CAO's home, and the values of the listed ones, before tests patch them."""
    home = constants.CAO_HOME_DIR
    in_home = {
        value.relative_to(home).as_posix(): f"constants.{name}"
        for name, value in vars(constants).items()
        if isinstance(value, Path) and value != home and value.is_relative_to(home)
    }
    listed = {}
    for line in _read_list("Files and folders"):
        if line.named_by != "-":
            module, _, name = line.named_by.rpartition(".")
            owner = importlib.import_module(f"cli_agent_orchestrator.{module}")
            listed[line.store] = getattr(owner, name, None)
    return in_home, listed


def test_the_list_has_the_path_constants_of_the_code(paths):
    in_home, listed = paths
    known = {line.store for line in _read_list("Files and folders")}
    missing = [f"{path} ({in_home[path]})" for path in sorted(set(in_home) - known)]
    wrong = [path for path, value in listed.items() if value != constants.CAO_HOME_DIR / path]
    assert not missing and not wrong, (
        f'"Files and folders" in test/{LIST.name} doesn\'t match the code. Without a line: '
        f"{', '.join(missing) or 'none'}. Moved or gone: {', '.join(wrong) or 'none'}. For a new "
        "path, copy a similar line and say whose data it holds; if you don't know, "
        '"not decided" and what is open is enough. Otherwise correct or delete the line.'
    )


def test_every_line_is_filled_in():
    parts = _read_list("Tables"), _read_list("Files and folders")
    stores = {line.store for part in parts for line in part}
    wrong = set()
    for part in parts:
        for line in part:
            kind, _, parent = line.owner.partition("from ")
            owner_ok = line.owner in OWNERS or (not kind and parent in stores - {line.store})
            once = [other.store for other in part].count(line.store) == 1
            answers_ok = {line.organisation, line.key_changes} <= ANSWERS and line.reason
            if not (once and owner_ok and answers_ok):
                wrong.add(line.store)
    assert not wrong, (
        f"These lines in test/{LIST.name} are listed twice, have an empty reason or use a word that "
        f"their column doesn't allow: {', '.join(sorted(wrong))}. The top of the file says which "
        'words are allowed; "from" must be followed by a store that is in the list.'
    )
