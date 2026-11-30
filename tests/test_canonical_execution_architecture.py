"""The canonical SQL execution architecture, enforced (#1693, #1681 S15).

Database object -> DatabaseQuery -> DBAdapter -> Provider. SQL is executed through
``DatabaseQuery.run`` alone; ``DBAdapter.execute_statements`` dispatches it to the
provider's own execution, or to the shared DBAPI path for a provider without one.
Driver-level execution therefore lives only in the provider layer: the provider
modules -- their execution, paging, native bulk and file loading, and their
internal catalog discovery, reflection and sequencing, all preserved as they are
(user, 2026-11-26) -- and the shared DBAPI path in DBAdapter.

Read from the source of every repository beside rey_lib, so an application that
opens its own cursor fails here rather than in review. A repository that is not
checked out beside rey_lib is not read.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Iterator

import pytest

REY_LIB = Path(__file__).resolve().parents[1]
APPS = REY_LIB.parent

#: The provider layer: where driver-level execution is the module's own business.
PROVIDER_MODULES = frozenset({
    "rey_lib/rey_lib/db/postgres_utils.py",
    "rey_lib/rey_lib/db/duckdb_utils.py",
    "rey_lib/rey_lib/db/mysql_utils.py",
    "rey_lib/rey_lib/db/sqlserver_utils.py",
    "rey_lib/rey_lib/db/bigquery_utils.py",
    "rey_lib/rey_lib/db/_sqlalchemy.py",
})
#: The shared DBAPI path: DBAdapter's execution for a provider without its own.
SHARED_PATH = ("rey_lib/rey_lib/db/db_adapter.py", "_execute_statements_over_dbapi")

#: The DBAPI and SQLAlchemy calls that execute SQL.
EXECUTION_PRIMITIVES = frozenset({"execute", "executemany", "executescript", "exec_driver_sql"})

#: Calls named ``execute`` that run no SQL, each by its place and receiver: the live
#: query's own act (which runs through DatabaseQuery.run), and non-database
#: operations that share the verb. A new one is reviewed and added here by name.
NOT_SQL_EXECUTION = frozenset({
    ("data_engine/data_engine/file_serve.py", "_execute", "query.execute"),
    ("data_engine/data_engine/serve.py", "_execute", "query.execute"),
    ("rey_db_admin/rey_db_admin/serve.py", "_execute", "query.execute"),
    ("rey_db_admin/rey_db_admin/serve.py", "_call", "query.execute"),
    ("rey_db_admin/rey_db_admin/serve.py", "_established", "query.execute"),
    ("rey_lib/rey_lib/data/column_transform.py", "_apply_transform_v2",
     "TRANSFORM_CHOICES[transform_type].execute"),
    ("rey_lib/rey_lib/data/column_transform.py", "_apply_transform_v2", "chosen.execute"),
    ("rey_lib/rey_lib/data/http_transform.py", "transform", "self.operation.execute"),
    ("rey_lib/rey_lib/files/manifest.py", "_reverse", "reverse.execute"),
    ("rey_lib/rey_lib/workflow/workflow_step.py", "run", "child.execute"),
})

#: Reaching a driver session or connection directly.
DRIVER_HANDLES = frozenset({"cursor", "core_connection", "raw_dbapi_connection",
                            "own_connection", "create_engine"})
DRIVER_MODULES = frozenset({"psycopg", "psycopg2", "pyodbc", "duckdb", "sqlite3", "mysql",
                            "connector"})

PROVIDER_NAMES = frozenset({Path(module).stem for module in PROVIDER_MODULES})
#: What may be taken from a provider module outside the layer: opening its connection
#: and reading its SQL files. Neither executes anything (trade_analyzer; its
#: connection handling is #752's).
PROVIDER_ENTRIES_OUTSIDE = frozenset({"get_connection", "init_db", "load_sql"})

_SKIPPED = {"tests", "venv", "node_modules", "dist", "build", "frontend", "__pycache__"}


def _sources() -> Iterator[tuple[str, ast.Module]]:
    """Every production Python module of every repository checked out beside rey_lib."""
    for repository in sorted(path for path in APPS.iterdir()
                             if path.is_dir() and not path.name.startswith(".")):
        for path in sorted(repository.rglob("*.py")):
            relative = path.relative_to(repository)
            if _SKIPPED & set(relative.parts) or any(part.startswith(".")
                                                     for part in relative.parts):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            yield f"{repository.name}/{relative.as_posix()}", tree


def _calls(tree: ast.Module) -> Iterator[tuple[str, ast.Call]]:
    """Each call in a module with the name of the top-level function holding it."""
    for node in tree.body:
        owner = node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
            else "<module>"
        bodies = [node]
        if isinstance(node, ast.ClassDef):
            bodies = [member for member in node.body]
        for body in bodies:
            name = body.name if isinstance(body, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                else owner
            for inner in ast.walk(body):
                if isinstance(inner, ast.Call):
                    yield name, inner


def _called(call: ast.Call) -> str:
    """The name a call invokes: the attribute, or the plain name."""
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return getattr(call.func, "id", "")


def _in_layer(module: str) -> bool:
    return module in PROVIDER_MODULES or module == SHARED_PATH[0]


def test_the_source_of_rey_lib_is_read() -> None:
    """A guard that reads nothing proves nothing."""
    read = {module for module, _ in _sources()}
    assert PROVIDER_MODULES <= read and SHARED_PATH[0] in read


def test_driver_execution_lives_only_in_the_provider_layer() -> None:
    offenders = []
    for module, tree in _sources():
        for owner, call in _calls(tree):
            if _called(call) not in EXECUTION_PRIMITIVES or not isinstance(call.func, ast.Attribute):
                continue
            if module in PROVIDER_MODULES or (module, owner) == SHARED_PATH:
                continue
            if (module, owner, ast.unparse(call.func)) in NOT_SQL_EXECUTION:
                continue
            offenders.append(f"{module}:{call.lineno} {owner}: {ast.unparse(call.func)}")
    assert offenders == [], (
        "SQL is executed through DatabaseQuery.run; only the provider layer runs a driver "
        "(#1693). Outside it:\n" + "\n".join(offenders)
    )


def test_only_database_query_reaches_the_execution_dispatch() -> None:
    offenders = []
    for module, tree in _sources():
        for owner, call in _calls(tree):
            if _called(call) not in ("execute_statements", "execute_page",
                                     "_execute_statements_over_dbapi"):
                continue
            if (module, owner) in (("rey_lib/rey_lib/db/database_query.py", "run"),
                                   ("rey_lib/rey_lib/db/db_adapter.py", "execute_statements")):
                continue
            offenders.append(f"{module}:{call.lineno} {owner}: {ast.unparse(call.func)}")
    assert offenders == [], (
        "DBAdapter's execution is reached through DatabaseQuery.run alone (#1693):\n"
        + "\n".join(offenders)
    )


def test_nothing_outside_the_provider_layer_reaches_a_driver() -> None:
    offenders = []
    for module, tree in _sources():
        if _in_layer(module):
            continue
        for owner, call in _calls(tree):
            name = _called(call)
            receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
            driver_connect = name == "connect" and receiver is not None and \
                ast.unparse(receiver).split(".")[-1] in DRIVER_MODULES
            if name in DRIVER_HANDLES or driver_connect:
                offenders.append(f"{module}:{call.lineno} {owner}: {ast.unparse(call.func)}")
    assert offenders == [], (
        "A session, cursor or driver connection is the provider layer's (#1693):\n"
        + "\n".join(offenders)
    )


def test_provider_modules_are_reached_only_through_the_adapter() -> None:
    offenders = []
    for module, tree in _sources():
        if _in_layer(module):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module \
                    and node.module.split(".")[-1] in PROVIDER_NAMES:
                taken = {alias.name for alias in node.names} - PROVIDER_ENTRIES_OUTSIDE
                if taken:
                    offenders.append(f"{module}:{node.lineno} imports {sorted(taken)}")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and isinstance(node.func.value, ast.Name) \
                    and node.func.value.id in PROVIDER_NAMES \
                    and node.func.attr not in PROVIDER_ENTRIES_OUTSIDE:
                offenders.append(f"{module}:{node.lineno} calls {ast.unparse(node.func)}")
    assert offenders == [], (
        "A provider module is reached through DBAdapter, which DatabaseQuery.run "
        "dispatches to (#1693):\n" + "\n".join(offenders)
    )


@pytest.mark.parametrize("module, names", [
    ("rey_lib.db.db_adapter", ("execute_sql", "query_rows", "execute_page", "execute_statement",
                               "call_proc", "call_proc_with_output")),
    ("rey_lib.db.postgres_utils", ("run_sql", "execute_named_sql", "query_rows",
                                   "execute_statement", "render_and_execute")),
    ("rey_lib.db.duckdb_utils", ("run_sql", "execute", "fetch", "execute_statement")),
    ("rey_lib.db.mysql_utils", ("query_rows", "call_proc", "call_proc_with_output",
                                "execute_statement")),
    ("rey_lib.db.sqlserver_utils", ("call_proc", "call_proc_with_output", "execute_statement")),
])
def test_the_retired_execution_surfaces_stay_retired(module: str, names: tuple[str, ...]) -> None:
    """Each was a second way to run SQL; its callers moved to DatabaseQuery.run (#1681)."""
    import importlib

    if module.endswith("sqlserver_utils"):
        pytest.importorskip("pyodbc")
    loaded = importlib.import_module(module)
    owner = getattr(loaded, "DBAdapter", loaded)
    assert [name for name in names if hasattr(owner, name)] == []
