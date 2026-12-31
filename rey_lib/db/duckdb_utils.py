"""
Generic DuckDB connection and query execution layer.

This module owns the database connection, SQL file loading, and raw query
execution. It has no knowledge of any application table, column, or business
rule — those belong in the application layer.

SQL files are loaded from a directory supplied at startup via init_db().
No SQL directory is assumed or hardcoded.

Public API
----------
init_db(db_path, sql_dir)           Set database path and load SQL files.
get_connection()                    Return an open DuckDB connection.
execute(conn, sql_name, params)     Execute a named SQL file.
fetch(conn, sql_name, params)       Execute and return all rows as raw tuples.
load_sql(name)                      Return the SQL string for a named query.
DB_PATH                             Public alias to the current database file path.

Governed SQL-file transformation
--------------------------------
open_memory_connection()            Caller-governed in-memory connection.
register_csv_source(conn, path)     Register a normalized CSV as relation source.
register_text_line_source(...)      Register a fixed-width file as source_lines.
load_sql_file(sql_path)             Return a governed .sql file's text unchanged.
fetch_sql_rows(conn, sql_text)      Execute SQL and return its columns and rows.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple, Optional

import duckdb

from rey_lib.errors.error_utils import AppError, ConfigError, DatabaseError
from rey_lib.errors.error_utils import UnsupportedDatabaseCapabilityError
from rey_lib.files.file_utils import read_text_file
from rey_lib.logs import AppLogger
from rey_lib.errors.error_utils import StateError

__all__ = [
    "DB_PATH",
    "init_db",
    "get_connection",
    "get_current_database",
    "list_database_objects",
    "execute_statements",
    "load_sql",
    "bulk_insert",
    "insert",
    "update",
    "delete",
    "fetch_rows",
    "MEMORY_DATABASE",
    "CSV_SOURCE_RELATION",
    "TEXT_LINE_SOURCE_RELATION",
    "TEXT_LINE_COLUMN",
    "SqlResult",
    "open_memory_connection",
    "register_csv_source",
    "register_text_line_source",
    "load_sql_file",
    "fetch_sql_rows",
    "default_file_select_sql",
    "file_source_expression",
]

_logger = AppLogger(__name__)


def _reason(exc: BaseException) -> str:
    """A driver failure as its class, which is DuckDB's error category (#1357).

    DuckDB's message can quote the row or value that failed, so it is not kept.
    """
    if isinstance(exc, AppError):
        # Already rey_lib's own governed message, not the driver's.
        return str(exc)
    return type(exc).__name__

# ---------------------------------------------------------------------------
# Neutral → DuckDB type map
#
# Callers may pass backend-neutral type names (e.g. 'TEXT', 'NVARCHAR(MAX)').
# Anything not in this map is used as-is.
# ---------------------------------------------------------------------------

def _config_value(db_cfg: Any, name: str) -> Any:
    """Read one field from a connection config, mapping or namespace alike."""
    if db_cfg is None:
        return None
    if isinstance(db_cfg, dict):
        return db_cfg.get(name)
    return getattr(db_cfg, name, None)


# ---------------------------------------------------------------------------
# Module-level state — set once at startup by init_db()
# ---------------------------------------------------------------------------

# Unset until init_db() is called — raises clearly if called too early.
_db_path: Path | None = None
_SQL: dict[str, str]  = {}

# Public alias — readable by application code.
DB_PATH: Path | None = None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def init_db(db_path: Path, sql_dir: Path) -> None:
    """
    Set the database file path and load all SQL files from sql_dir.

    Must be called once at application startup before any call to
    get_connection() or execute(). Calling it again replaces the existing
    state — useful in tests.

    Parameters
    ----------
    db_path : Path
        Path to the DuckDB database file. Created on first connection if
        it does not exist. Parent directories are created automatically.
    sql_dir : Path
        Directory containing .sql files. All *.sql files are loaded at
        this point — failure is immediate if the directory is missing.

    Raises
    ------
    FileNotFoundError
        If sql_dir does not exist.
    """
    global _db_path, DB_PATH, _SQL

    if not sql_dir.exists():
        raise FileNotFoundError(
            f"SQL directory not found: {sql_dir}\n"
            f"Expected a directory containing *.sql files."
        )

    _db_path = Path(db_path).expanduser().resolve()
    DB_PATH  = _db_path

    _SQL = {
        p.stem: p.read_text(encoding="utf-8")
        for p in sorted(sql_dir.glob("*.sql"))
    }

    _logger.debug(
        "DuckDB initialised — db: %s, sql: %s (%d file(s))",
        _db_path, sql_dir, len(_SQL),
    )


def get_connection(db_cfg: Any = None, *, ctx: Any = None) -> duckdb.DuckDBPyConnection:
    """
    Return an open DuckDB connection for ``db_cfg``.

    This is the connection the shared adapter dispatches to, so a caller that
    selects a DuckDB connection by name gets one the same way it would get any
    other backend's — there is no separate path for DuckDB.

    The configuration decides what is opened:

    * ``database: ':memory:'`` opens a private in-memory database, which is
      what a connection that queries files rather than storing them declares.
    * ``path`` opens that file, creating it and its parent on first use.

    With no configuration the module state set by :func:`init_db` is used, so
    applications that initialise DuckDB once at startup are unaffected.

    Parameters
    ----------
    db_cfg : Any
        A connection config exposing ``database`` and/or ``path``. Optional.
    ctx : Any
        Accepted so every backend answers the adapter's call the same way.
        DuckDB opens a file and takes no credential, so there is nothing here
        to read from the environment.

    Returns
    -------
    duckdb.DuckDBPyConnection
        Open connection. Caller is responsible for closing it.

    Raises
    ------
    StateError
        If no configuration is supplied and init_db() has not been called.
    DatabaseError
        If the database cannot be opened: the driver refuses it, or its
        parent directory cannot be created (backlog 1033).
    """
    database = str(_config_value(db_cfg, "database") or "")
    if database == MEMORY_DATABASE:
        target = MEMORY_DATABASE
    else:
        configured = _config_value(db_cfg, "path") or (database or None)
        if configured:
            target = str(Path(str(configured)).expanduser().resolve())
        else:
            _require_init()
            target = str(_db_path)

    # An open failure is the canonical DatabaseError, as postgres_utils raises
    # it, so callers on the AppError path see a database failure, not a driver's.
    try:
        if target == MEMORY_DATABASE:
            return duckdb.connect(MEMORY_DATABASE, config=dict(_OFFLINE_CONNECTION_CONFIG))
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        return duckdb.connect(target)
    except (duckdb.Error, OSError) as exc:
        raise DatabaseError(f"duckdb_utils: failed to open '{target}': {_reason(exc)}") from None


def load_sql(name: str) -> str:
    """
    Return the preloaded SQL string for a named query.

    Parameters
    ----------
    name : str
        SQL filename stem without .sql extension.

    Returns
    -------
    str
        SQL text ready for execution.

    Raises
    ------
    RuntimeError
        If init_db() has not been called yet.
    KeyError
        If no SQL file with that stem was found in the configured sql_dir.
    """
    _require_init()
    if name not in _SQL:
        raise ConfigError(
            f"SQL query '{name}' not found. "
            f"Available: {sorted(_SQL.keys())}"
        )
    return _SQL[name]


def execute_statements(
    conn: duckdb.DuckDBPyConnection,
    sql_text: str,
    *,
    params: dict[str, Any] | None = None,
    limit: int | None = 1_000,
    result_mode: str = "dataset_result",
    commit: bool = False,
    inserted_key: bool = False,
    batch_size: int | None = None,
) -> list[Any]:
    """Run on the caller's session and return DuckDB's last exposed result.

    DuckDB's cursor() opens another transaction context. Executing on the
    supplied connection preserves its transaction, temporary objects and
    lifetime; by default this operation neither commits nor closes the
    caller's session.

    ``result_mode="no_return"`` executes the text and collects nothing; DuckDB
    raises from ``execute`` for a failure in any statement of the text.
    ``limit=None`` reads every row. Named parameters and ``scalar_result`` are
    not executed here (#1683) and are declined before anything runs. Text this
    provider's builders wrote with positional markers runs with its positional
    values (#1687); ``inserted_key`` needs nothing more, since that text
    returns the key (``RETURNING``).

    ``commit=True`` (#656) runs the text in a transaction the execution owns:
    begun before the text, committed when it succeeds, rolled back when it
    fails. A connection already holding a caller transaction is refused before
    anything runs and that transaction is left untouched. Transaction control in
    the text is DuckDB's to answer: a ``BEGIN`` inside the owned transaction is
    refused by DuckDB, which fails the text and rolls it back; a ``COMMIT``
    ends the owned transaction early, and what it committed stays committed if
    a later statement fails.
    """
    from rey_lib.db.database_query import StatementResult

    if isinstance(params, dict) and params or result_mode == "scalar_result":
        raise UnsupportedDatabaseCapabilityError(
            "duckdb_utils: named parameters and scalar_result are not executed by "
            "execute_statements; nothing was executed."
        )
    if batch_size is not None:
        # The bulk path's native batching (#1688): executemany per batch of value
        # rows, on the caller's connection; nothing is collected.
        if commit or isinstance(params, dict):
            raise UnsupportedDatabaseCapabilityError(
                "duckdb_utils: batched execution takes value rows and no commit; "
                "nothing was executed."
            )
        rows = list(params or [])
        size = max(1, int(batch_size))
        try:
            for start in range(0, len(rows), size):
                conn.executemany(sql_text, rows[start:start + size])
        except duckdb.Error as exc:
            raise DatabaseError(f"duckdb_utils: execution failed: {_reason(exc)}") from None
        return []
    positional = list(params) if params and not isinstance(params, dict) else None
    if commit:
        _begin_owned_transaction(conn)
    try:
        result = conn.execute(sql_text) if positional is None else conn.execute(sql_text, positional)
        answer: list[Any] = []
        if result_mode == "dataset_result":
            columns = [str(column[0]) for column in result.description or []]
            values = (result.fetchall() if limit is None
                      else result.fetchmany(max(1, int(limit)))) if columns else []
            count = result.rowcount
            if count < 0 and columns == ["Count"] and values and _changes_rows(conn, sql_text):
                # DuckDB reports -1 and answers a row-changing statement with a
                # one-row Count result instead (#1686): that is its affected count.
                count = int(values[0][0])
            answer = [StatementResult(
                columns=columns,
                rows=[dict(zip(columns, row)) for row in values],
                row_count=count if count >= 0 else None,
            )]
        if commit:
            # Commits the owned transaction; quiet when the text already ended it.
            conn.commit()
        return answer
    except duckdb.Error as exc:
        if commit:
            _roll_back_owned_transaction(conn)
        raise DatabaseError(f"duckdb_utils: execution failed: {_reason(exc)}") from None


#: The statements DuckDB answers with a one-row Count of the rows they changed.
_ROW_CHANGING_STATEMENTS = frozenset({
    duckdb.StatementType.INSERT, duckdb.StatementType.UPDATE, duckdb.StatementType.DELETE,
})


def _changes_rows(conn: duckdb.DuckDBPyConnection, sql_text: str) -> bool:
    """Whether DuckDB's own parser says the text's last statement changes rows (#1686).

    A column named Count is not evidence on its own: a query may name one. The
    statement type is DuckDB's, read from its parser; nothing here reads the text.
    """
    statements = conn.extract_statements(sql_text)
    return bool(statements) and statements[-1].type in _ROW_CHANGING_STATEMENTS


def _begin_owned_transaction(conn: duckdb.DuckDBPyConnection) -> None:
    """Begin the execution's own transaction, or refuse a caller's that is open.

    DuckDB states no transaction status; it refuses to begin a transaction inside
    one, and that refusal is the answer -- the caller's transaction is not touched.

    Raises:
        DatabaseError: When the connection holds a transaction, or cannot begin one.
    """
    try:
        conn.execute("BEGIN TRANSACTION")
    except duckdb.TransactionException:
        raise DatabaseError(
            "duckdb_utils: a commit was requested on a connection that already holds a "
            "transaction; nothing was executed and that transaction is left as it was."
        ) from None
    except duckdb.Error as exc:
        raise DatabaseError(f"duckdb_utils: execution failed: {_reason(exc)}") from None


def _roll_back_owned_transaction(conn: duckdb.DuckDBPyConnection) -> None:
    """Roll back the owned transaction after a failure; none left open is no failure.

    The text may have ended the owned transaction itself (``COMMIT``) before it
    failed; DuckDB then has nothing to roll back, and says so.
    """
    try:
        conn.rollback()
    except duckdb.TransactionException:
        _logger.debug("duckdb_utils: the failed text left no transaction to roll back")


def bulk_insert(
    conn: duckdb.DuckDBPyConnection,
    schema: str,
    table: str,
    rows: list[dict[str, Any]],
    columns: list[str],
) -> tuple[Any, Any, int]:
    """
    Built here -- the text, its value rows and their count as one batch -- and
    executed natively by the table through ``DatabaseQuery.run`` (#1688).

    Insert rows into schema.table using executemany.

    Parameters
    ----------
    conn : duckdb.DuckDBPyConnection
        Open DuckDB connection.
    schema : str
        Target schema name (e.g. 'main').
    table : str
        Target table name.
    rows : list[dict[str, Any]]
        Row dicts; keys must include every entry of columns.
    columns : list[str]
        Column names defining insert order.

    Returns
    -------
    int
        Number of rows inserted.
    """
    if not rows:
        return None, [], 0
    placeholders = ", ".join(["?" ] * len(columns))
    col_list     = ", ".join(f'"{c}"' for c in columns)
    sql          = (
        f'INSERT INTO "{schema}"."{table}" ({col_list}) '
        f'VALUES ({placeholders})'
    )
    values = [tuple(row[c] for c in columns) for row in rows]
    return sql, values, len(values)


def _bound_value(value: Any) -> Any:
    """A value as this provider binds it: a mapping or list travels as JSON text."""
    if isinstance(value, (dict, list)):
        import json

        return json.dumps(value, default=str)
    return value


def _single_primary_key(conn: duckdb.DuckDBPyConnection, schema: str, table: str) -> str:
    """The table's one primary-key column, read from this provider's schema metadata.

    Raises:
        DatabaseError: When the table has no primary key, or more than one column in it.
    """
    tables = schema_metadata(conn, schema).get("tables") or []
    entry = next((item for item in tables if item.get("name") == table), {})
    columns = list((entry.get("primary_key") or {}).get("constrained_columns") or [])
    if len(columns) != 1:
        raise DatabaseError(
            f"insert: {schema}.{table} has {len(columns)} primary-key column(s); "
            "insert needs exactly one."
        )
    return str(columns[0])


def _matching(criteria: dict[str, Any]) -> tuple[str, list[Any]]:
    """The equality conditions for ``criteria``, joined with AND, and their bound values.

    A criterion of None matches NULL.
    """
    conditions: list[str] = []
    values: list[Any] = []
    for name, value in criteria.items():
        if value is None:
            conditions.append(f"{quote_identifier(name)} IS NULL")
        else:
            conditions.append(f"{quote_identifier(name)} = ?")
            values.append(_bound_value(value))
    return " AND ".join(conditions), values


def insert(
    conn: duckdb.DuckDBPyConnection, schema: str, table: str, row: dict[str, Any],
) -> tuple[Any, Any]:
    """Insert one row into a table with one primary-key column; that row's key value.

    Built here and executed by the table through ``DatabaseQuery.run``
    (#1687): the answer is the statement and its parameters.

    The primary key is read from this provider's schema metadata, and the row's
    value of it comes back from the insert itself (``RETURNING``). Every value
    is a bound parameter; a mapping or list is bound as JSON text.

    Raises:
        DatabaseError: If the table has no single-column primary key or the insert fails.
    """
    key = _single_primary_key(conn, schema, table)
    columns = list(row)
    target = f"{quote_identifier(schema)}.{quote_identifier(table)}"
    listed = ", ".join(quote_identifier(name) for name in columns)
    placeholders = ", ".join("?" for _ in columns)
    sql = (
        f"INSERT INTO {target} ({listed}) VALUES ({placeholders}) "
        f"RETURNING {quote_identifier(key)}"
    )
    return sql, [_bound_value(row[name]) for name in columns]


def update(
    conn: duckdb.DuckDBPyConnection,
    schema: str,
    table: str,
    values: dict[str, Any],
    criteria: dict[str, Any],
) -> tuple[Any, Any]:
    """Set ``values`` on the rows matching every ``criteria`` equality; the rows affected.

    Built here and executed by the table through ``DatabaseQuery.run``
    (#1687): the answer is the statement and its parameters.

    Every value is a bound parameter. It does not commit.

    Raises:
        DatabaseError: If the update fails.
    """
    assignments = ", ".join(f"{quote_identifier(name)} = ?" for name in values)
    condition, condition_values = _matching(criteria)
    target = f"{quote_identifier(schema)}.{quote_identifier(table)}"
    sql = f"UPDATE {target} SET {assignments} WHERE {condition}"
    return sql, [*(_bound_value(value) for value in values.values()), *condition_values]


def delete(
    conn: duckdb.DuckDBPyConnection, schema: str, table: str, criteria: dict[str, Any],
) -> tuple[Any, Any]:
    """Remove the rows matching every ``criteria`` equality; the rows affected.

    Built here and executed by the table through ``DatabaseQuery.run``
    (#1687): the answer is the statement and its parameters.

    Every value is a bound parameter. It does not commit.

    Raises:
        DatabaseError: If the delete fails.
    """
    condition, condition_values = _matching(criteria)
    target = f"{quote_identifier(schema)}.{quote_identifier(table)}"
    sql = f"DELETE FROM {target} WHERE {condition}"
    return sql, condition_values


def get_table_columns(
    conn: duckdb.DuckDBPyConnection,
    schema: str,
    table: str,
) -> list[str]:
    """Return one table's column names in ordinal order.

    The adapter's describe contract, answered for DuckDB. It was DECLARED and
    not implemented, and the gap was not cosmetic: the loader asks this to
    decide whether its destination exists and what to validate a file
    against, so DuckDB could create a table and insert into it but could not
    be the destination of a load at all.

    Ordinal order, because that is what the contract promises and what an
    insert column list is built from -- alphabetical would silently reorder
    every insert built from it.

    Read from ``information_schema``, as ``DatabaseTable.exists`` asks DuckDB,
    so both answers come from the same catalog rather than one of them from a
    PRAGMA that could disagree.

    Args:
        conn: Open connection handle.
        schema: The table's schema.
        table: The table.

    Returns:
        Column names in ordinal order. An EMPTY LIST means the table does not
        exist -- a table that does exist always has at least one column, which
        is what lets a caller tell the two apart.
    """
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = ? AND table_name = ? "
        "ORDER BY ordinal_position",
        [schema, table],
    ).fetchall()
    return [str(row[0]) for row in rows]


# ---------------------------------------------------------------------------
# Governed SQL-file transformation
#
# A caller-owned connection queries one registered source file. Nothing here
# is module state: the connection lives for the length of one transformation
# and closes with it, so concurrent transformations cannot see each other.
# ---------------------------------------------------------------------------

# The logical relation names governed SQL is written against. Transformation
# SQL never names a physical path — it selects from these.
CSV_SOURCE_RELATION       = "source"
TEXT_LINE_SOURCE_RELATION = "source_lines"

# Fixed-width input is one opaque line per row. The SQL file defines columns
# from it with substr, trim, and try_cast.
TEXT_LINE_COLUMN = "line"

# A delimiter that cannot occur in text a caller would fixed-width parse, so
# every physical line arrives as exactly one field.
_TEXT_LINE_DELIMITER = "\x1f"

# Ordinary execution is local and offline. DuckDB otherwise fetches and loads
# known extensions on demand, which is a network call from inside a query.
# The database name a connection declares when it holds nothing of its own.
MEMORY_DATABASE = ":memory:"

_OFFLINE_CONNECTION_CONFIG: dict[str, Any] = {
    "autoinstall_known_extensions": False,
    "autoload_known_extensions":    False,
}


class SqlResult(NamedTuple):
    """One query's column names and rows, in the order the query declared."""

    columns: list[str]
    rows: list[tuple]


@contextmanager
def open_memory_connection() -> Iterator[duckdb.DuckDBPyConnection]:
    """
    Yield an in-memory DuckDB connection that closes deterministically.

    The connection is caller-governed: it holds no module state, persists
    nothing, and is closed on both success and failure. Extension autoload
    and autoinstall are disabled, so ordinary execution performs no network
    access.

    Yields
    ------
    duckdb.DuckDBPyConnection
        Open connection to a private in-memory database.
    """
    conn = duckdb.connect(":memory:", config=dict(_OFFLINE_CONNECTION_CONFIG))
    try:
        yield conn
    finally:
        conn.close()


def register_csv_source(
    conn: duckdb.DuckDBPyConnection,
    source_path: Path | str,
    *,
    relation_name: str = CSV_SOURCE_RELATION,
    delimiter: str | None = None,
    encoding: str | None = None,
) -> None:
    """
    Register a normalized CSV file as a logical relation.

    The file's first row is its header — DuckDB is told so rather than left
    to discover it, because header discovery already happened upstream and
    belongs to exactly one owner. Every column is VARCHAR so transformation
    SQL casts deliberately, and short rows are padded with NULL rather than
    rejected.

    Parameters
    ----------
    conn : duckdb.DuckDBPyConnection
        Open connection to register the relation on.
    source_path : Path | str
        Normalized CSV file to read. Never modified.
    relation_name : str
        Logical relation name governed SQL selects from.
    delimiter : str | None
        Field separator. DuckDB's default applies when omitted.
    encoding : str | None
        Source encoding. DuckDB's default applies when omitted.

    Raises
    ------
    DatabaseError
        If the file cannot be registered as a relation.
    """
    options: dict[str, Any] = {
        "header":       True,
        "all_varchar":  True,
        "null_padding": True,
    }
    if delimiter is not None:
        options["delimiter"] = delimiter
    if encoding is not None:
        options["encoding"] = encoding

    path = Path(source_path).expanduser()
    try:
        relation = conn.read_csv(str(path), **options)
        relation.create_view(relation_name, replace=True)
    except duckdb.Error as exc:
        raise DatabaseError(
            f"Could not register CSV source '{path}' as relation "
            f"'{relation_name}': {_reason(exc)}"
        ) from None

    _logger.debug(
        "Registered CSV relation '%s' from %s", relation_name, path
    )


def insert_from_path(
    conn: duckdb.DuckDBPyConnection,
    schema: str,
    table: str,
    source_path: Path | str,
    columns: list[str],
) -> int:
    """Insert straight from a file DuckDB can read, without materializing it.

    The equivalent of reading the file into records and inserting them, done
    by the engine over the file itself. Nothing here decides WHETHER that is
    appropriate -- a caller asks for it only when it has established that the
    destination exists, that the source declares its structure, and that the
    transform has an equivalent non-row form.

    **RETURNS THE ENGINE'S COUNT, and the count is load-bearing.** A caller
    reproduces the empty-source refusal from it, so a wrong answer would
    silently accept a file with nothing in it:

        > 0   that many rows were inserted
          0   the source held no rows; nothing was added

    Read from the result set, NOT from ``rowcount``. DuckDB returns the
    inserted count as a one-row, one-column result, and reports ``rowcount``
    as ``-1`` for the same statement -- so the obvious attribute is the wrong
    one, and reaching for it would report "no rows" for every load.

    **NO TRANSACTION IS OPENED HERE.** The statement is atomic: a failure
    part-way through leaves the destination exactly as it was and the
    connection usable. Wrapping it would add a boundary whose rollback could
    reach further than this one statement, which is the opposite of what a
    caller sharing a connection needs.

    **A LOAD TAKING THIS PATH FORGOES THE WIDENING RETRY.** That repair
    measures the widest value per column from the records, and there are no
    records here. It costs nothing for this provider, which does not enforce
    ``VARCHAR(n)`` and declares no truncation error at all -- but a provider
    that truncates should weigh it before implementing this.

    Parameters
    ----------
    conn : duckdb.DuckDBPyConnection
        Open DuckDB connection. The caller owns it and its commit.
    schema : str
        Target schema name.
    table : str
        Target table name.
    source_path : Path | str
        The file to read. Its extension selects the reader; a format DuckDB
        cannot read is refused rather than guessed at.
    columns : list[str]
        Column names, in insert order. Selected by name from the source, so
        the source's own column order does not have to match.

    Returns
    -------
    int
        Rows inserted. Zero for a source holding no rows.

    Raises
    ------
    ConfigError
        If the path is empty or its format has no DuckDB reader.
    DatabaseError
        If the insert fails.
    """
    source = file_source_expression(source_path)
    col_list = ", ".join(f'"{name}"' for name in columns)
    sql = (
        f'INSERT INTO "{schema}"."{table}" ({col_list}) '
        f'SELECT {col_list} FROM {source}'
    )
    try:
        result = conn.execute(sql).fetchall()
    except duckdb.Error as exc:
        raise DatabaseError(
            f"Could not insert into {schema}.{table} from "
            f"'{source_path}': {_reason(exc)}"
        ) from None

    # One row, one column. Defended rather than indexed blindly: this number
    # is what the caller's empty-source refusal is built on, so an unexpected
    # shape must not silently become zero.
    if not result or not result[0]:
        raise DatabaseError(
            f"Insert into {schema}.{table} from '{source_path}' did not "
            f"report how many rows it inserted."
        )
    return int(result[0][0])


def register_text_line_source(
    conn: duckdb.DuckDBPyConnection,
    source_path: Path | str,
    *,
    relation_name: str = TEXT_LINE_SOURCE_RELATION,
    encoding: str | None = None,
) -> None:
    """
    Register a fixed-width file as one raw text line per row.

    The relation has a single VARCHAR column holding the line exactly as it
    appears — quoting and embedded separators are not interpreted. Column
    positions are the referenced SQL file's business; no schema is inferred
    here and no second fixed-width parser exists.

    Parameters
    ----------
    conn : duckdb.DuckDBPyConnection
        Open connection to register the relation on.
    source_path : Path | str
        Fixed-width source file. Never modified.
    relation_name : str
        Logical relation name governed SQL selects from.
    encoding : str | None
        Source encoding. DuckDB's default applies when omitted.

    Raises
    ------
    DatabaseError
        If the file cannot be registered as a relation.
    """
    options: dict[str, Any] = {
        "header":     False,
        "columns":    {TEXT_LINE_COLUMN: "VARCHAR"},
        "delimiter":  _TEXT_LINE_DELIMITER,
        "quotechar":  "",
        "escapechar": "",
    }
    if encoding is not None:
        options["encoding"] = encoding

    path = Path(source_path).expanduser()
    try:
        relation = conn.read_csv(str(path), **options)
        relation.create_view(relation_name, replace=True)
    except duckdb.Error as exc:
        raise DatabaseError(
            f"Could not register text-line source '{path}' as relation "
            f"'{relation_name}': {_reason(exc)}"
        ) from None

    _logger.debug(
        "Registered text-line relation '%s' from %s", relation_name, path
    )


# How DuckDB reads each file format. One entry per extension, so a caller with
# a path never has to know which reader its format needs.
#
# The CSV form matches register_csv_source: the first row names the columns,
# every column is VARCHAR so a caller casts deliberately, and short rows are
# padded rather than rejected.
_FILE_SOURCE_EXPRESSIONS: dict[str, str] = {
    ".csv":     "read_csv({literal}, header = true, all_varchar = true, null_padding = true)",
    ".jsonl":   "read_json_auto({literal}, format = 'newline_delimited')",
    ".ndjson":  "read_json_auto({literal}, format = 'newline_delimited')",
    ".json":    "read_json_auto({literal})",
    ".parquet": "read_parquet({literal})",
    # Spreadsheets are deliberately absent. read_xlsx lives in DuckDB's excel
    # extension, which is not in the default build and which these connections
    # do not load — they run offline. A workbook reaches the Workbench as the
    # CSV it is converted to upstream.
}


def _sql_string_literal(value: str) -> str:
    """Quote one value as a SQL string, doubling any quote it contains."""
    return "'" + str(value).replace("'", "''") + "'"


def quote_identifier(name: str) -> str:
    """Quote one column name, doubling any quote it contains.

    Here rather than borrowed from another provider: postgres, mysql and
    sqlserver each keep their own, because how an identifier is written is
    the server's rule and not a shared one.

    A JSON document's key becomes a column name and is not under anyone's
    control -- ``{"asset \"list\"": [...]}`` is legal JSON -- so the doubling
    is load-bearing rather than defensive.
    """
    return '"' + str(name).replace('"', '""') + '"'


#: A named ``:name`` parameter -- never a ``::`` cast or part of a word.
_NAMED_PARAMETER = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")


def fetch_rows(
    conn: duckdb.DuckDBPyConnection, sql_text: str, params: dict[str, Any],
) -> list[dict[str, Any]]:
    """Run one read query with named ``:name`` parameters and return its rows.

    A connector primitive: the statement is the caller's, and binding is this
    driver's -- DuckDB names a parameter ``$name``, so each ``:name`` is written
    that way and the values are bound by name. It does NOT commit.

    Raises:
        DatabaseError: If the query fails.
    """
    statement = _NAMED_PARAMETER.sub(lambda match: "$" + match.group(1), sql_text)
    try:
        result = conn.execute(statement, dict(params))
        names = [column[0] for column in result.description or []]
        return [dict(zip(names, row)) for row in result.fetchall()]
    except duckdb.Error as exc:
        raise DatabaseError(f"fetch_rows failed: {_reason(exc)}") from None


def table_native_definition(
    conn: duckdb.DuckDBPyConnection, schema: str, table: str,
) -> str:
    """The CREATE TABLE statement DuckDB's catalog holds for one table, as it holds it.

    A metadata primitive: the server's own definition, retrieved from
    ``duckdb_tables()`` -- never composed here. Empty when there is none.
    """
    rows = fetch_rows(
        conn,
        "SELECT sql FROM duckdb_tables() WHERE schema_name = :schema AND table_name = :table",
        {"schema": schema, "table": table},
    )
    return str(rows[0]["sql"]) if rows else ""


def schema_metadata(
    conn: duckdb.DuckDBPyConnection, schema: str, *, database_name: str = "",
    table: str = "",
) -> dict[str, Any]:
    """The schema's structure facts, in the shape every provider answers (backlog 725).

    ``database_name`` is accepted and not used: DuckDB reads the connection's catalog
    (backlog 727; SQL Server's reads use it).

    A metadata primitive, from DuckDB's own catalog functions and the current
    database only: tables with their keys, indexes and constraints, and views,
    by name. A foreign key's referenced table is in the same schema (DuckDB
    reports no schema for it). NOT NULL entries are column facts and are not
    constraints here. No column facts and no view definitions; nothing here
    constructs a database object.
    """
    where = {"schema": schema, **({"table": table} if table else {})}
    only = " AND table_name = :table" if table else ""
    names = [str(row["table_name"]) for row in fetch_rows(
        conn,
        "SELECT table_name FROM duckdb_tables() WHERE schema_name = :schema "
        f"AND database_name = current_database() AND NOT internal{only} ORDER BY table_name",
        where,
    )]
    tables: dict[str, dict[str, Any]] = {
        name: {"name": name, "primary_key": {}, "foreign_keys": [], "indexes": [],
               "unique_constraints": [], "check_constraints": []}
        for name in names
    }
    for row in fetch_rows(
        conn,
        "SELECT table_name, constraint_type, constraint_name, constraint_column_names, "
        "referenced_table, referenced_column_names FROM duckdb_constraints() "
        f"WHERE schema_name = :schema AND database_name = current_database(){only} "
        "ORDER BY table_name, constraint_index",
        where,
    ):
        table = tables.get(str(row["table_name"]))
        if table is None:
            continue
        kind = str(row["constraint_type"]).upper()
        name = row["constraint_name"]
        columns = [str(c) for c in (row["constraint_column_names"] or [])]
        if kind == "PRIMARY KEY":
            table["primary_key"] = {"name": name, "constrained_columns": columns}
        elif kind == "FOREIGN KEY":
            table["foreign_keys"].append({
                "name": name, "constrained_columns": columns, "referred_schema": schema,
                "referred_table": row["referenced_table"],
                "referred_columns": [str(c) for c in (row["referenced_column_names"] or [])],
            })
        elif kind == "UNIQUE":
            table["unique_constraints"].append({"name": name, "column_names": columns})
        elif kind == "CHECK":
            table["check_constraints"].append({"name": name})
    for row in fetch_rows(
        conn,
        "SELECT table_name, index_name, is_unique, expressions FROM duckdb_indexes() "
        f"WHERE schema_name = :schema AND database_name = current_database(){only} "
        "ORDER BY table_name, index_name",
        where,
    ):
        table = tables.get(str(row["table_name"]))
        if table is None:
            continue
        expressions = str(row["expressions"] or "").strip().strip("[]")
        table["indexes"].append({
            "name": row["index_name"],
            "column_names": [part.strip() for part in expressions.split(",") if part.strip()],
            "unique": bool(row["is_unique"]),
        })
    views = [] if only else [{"name": str(row["view_name"])} for row in fetch_rows(
        conn,
        "SELECT view_name FROM duckdb_views() WHERE schema_name = :schema "
        "AND database_name = current_database() AND NOT internal ORDER BY view_name",
        where,
    )]
    return {"tables": list(tables.values()), "views": views}


def table_column_catalog(
    conn: duckdb.DuckDBPyConnection, schema: str, table: str, *, database_name: str = "",
) -> list[dict[str, Any]] | None:
    """One table's or view's columns as DuckDB's catalog states them, in column order.

    ``database_name`` is accepted and not used: DuckDB reads the connection's catalog
    (backlog 727; SQL Server's reads use it).

    A metadata primitive (backlog 724): what the server says, not DDL, read
    from ``duckdb_columns()``. The default is already SQL text. ``None`` when
    the catalog returns no column: a table or view has at least one, so none
    means it is absent or not shown to this connection -- the columns are not
    available, which is not the same as there being none (#3040).

    Returns:
        ``{"name", "type", "default", "nullable"}`` per column, or ``None``.
    """
    rows = fetch_rows(
        conn,
        "SELECT column_name, data_type, column_default, is_nullable "
        "FROM duckdb_columns() "
        "WHERE schema_name = :schema AND table_name = :table AND NOT internal "
        "ORDER BY column_index",
        {"schema": schema, "table": table},
    )
    if not rows:
        return None
    return [
        {
            "name": str(row["column_name"]),
            "type": str(row["data_type"]),
            "default": row["column_default"],
            "nullable": bool(row["is_nullable"]),
        }
        for row in rows
    ]


def table_exists(
    conn: duckdb.DuckDBPyConnection, catalog: str, schema: str, table: str,
) -> bool:
    """Whether information_schema.tables holds a row for this schema and name.

    A metadata primitive (backlog 698): the provider's catalog answer only --
    what "exists" means is DatabaseTable's. ``catalog`` takes no part here.
    """
    return bool(fetch_rows(
        conn,
        "SELECT 1 AS present FROM information_schema.tables "
        "WHERE table_schema = :schema AND table_name = :table",
        {"schema": schema, "table": table},
    ))


def schema_definition(conn: duckdb.DuckDBPyConnection, schema: str) -> str:
    """One schema's own definition: made where it is not already there."""
    return f"CREATE SCHEMA IF NOT EXISTS {quote_identifier(schema)};"


def stored_source_definition(conn: duckdb.DuckDBPyConnection, definition: str) -> str:
    """A stored source, ended with a semicolon as DuckDB's script is."""
    return definition if definition.endswith(";") else definition + ";"


# What a table's creation statement creates besides the table, as DuckDB states it.
_CREATION_INCLUDES: dict[str, bool] = {"constraints": True, "indexes": False}


def table_creation_includes(conn: duckdb.DuckDBPyConnection, what: str) -> bool:
    """Whether a table's creation also creates its ``constraints`` or ``indexes``.

    Raises:
        DatabaseError: When ``what`` is neither.
    """
    if what not in _CREATION_INCLUDES:
        raise DatabaseError(
            f"whether a duckdb table's creation includes its {what} is not stated")
    return _CREATION_INCLUDES[what]


def commits_table_ddl(conn: duckdb.DuckDBPyConnection) -> bool:
    """Whether a table's DDL commits as it runs: DuckDB's is transactional, so it does not."""
    return False


def widen_column_statement(
    conn: duckdb.DuckDBPyConnection, table: str, column: str, new_type: str,
) -> str:
    """The statement that changes one column of ``table`` to a wider type, in DuckDB's form."""
    return f"ALTER TABLE {table} ALTER COLUMN {quote_identifier(column)} TYPE {new_type}"


def create_table_statement(conn: duckdb.DuckDBPyConnection, table: str, listed: str) -> str:
    """The statement that creates ``table`` from its column lines, one tab-indented each."""
    return f"CREATE TABLE {table} (\n\t{listed}\n)"


def drop_table_statement(conn: duckdb.DuckDBPyConnection, table: str) -> str:
    """The statement that drops ``table`` itself, with no CASCADE."""
    return f"DROP TABLE {table}"


def delete_rows_statement(conn: duckdb.DuckDBPyConnection, table: str) -> str:
    """The statement that removes every row of ``table``."""
    return f"DELETE FROM {table}"


def open_statement(conn: duckdb.DuckDBPyConnection, relation: str, columns: list[str]) -> str:
    """The statement that opens a relation: on every column, or on those named, one a line."""
    if not columns:
        return f"SELECT * FROM {relation};"
    listed = ",\n    ".join(columns)
    return f"SELECT\n    {listed}\nFROM {relation};"


def replace_table_plan(
    conn: duckdb.DuckDBPyConnection, *, table: str, source: str, name: str, retired: str,
    local_source: str, staging_catalog: str, new_name: str,
) -> tuple[str, list[str], list[str]]:
    """The statements that put ``source`` in the place of ``table``, as DuckDB does it."""
    return "each", [f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM {source}"], []


def view_native_definition(conn: duckdb.DuckDBPyConnection, schema: str, view: str) -> str:
    """The CREATE VIEW statement DuckDB's catalog holds (duckdb_views()).

    A metadata primitive (backlog 698): retrieved, never composed here. Empty
    when there is none.
    """
    rows = fetch_rows(
        conn,
        "SELECT sql FROM duckdb_views() WHERE schema_name = :schema AND view_name = :view",
        {"schema": schema, "view": view},
    )
    return str(rows[0]["sql"]) if rows else ""


def column_states_null(conn: duckdb.DuckDBPyConnection) -> bool:
    """Whether a nullable column's definition says NULL: DuckDB's is written without one."""
    return False


def view_definition(conn: duckdb.DuckDBPyConnection, schema: str, view: str) -> str:
    """One view's own DDL: the whole statement DuckDB's catalog holds, which already ends."""
    return view_native_definition(conn, schema, view).rstrip()


def replace_rows_plan(
    conn: duckdb.DuckDBPyConnection, table: str, source: str, listed: str,
) -> tuple[str, list[str], list[str]]:
    """The statements that replace ``table``'s rows with ``source``'s, as DuckDB does it.

    ``table`` and ``source`` are quoted references and ``listed`` the quoted column list.
    Returns ``(mode, statements, undo)``. One call that holds its own transaction; when it
    fails the transaction is left open, and the caller runs ``undo`` to close it.
    """
    removal = delete_rows_statement(conn, table)
    copy = f"INSERT INTO {table} ({listed}) SELECT {listed} FROM {source}"
    return "atomic", [f"BEGIN TRANSACTION; {removal}; {copy}; COMMIT"], ["ROLLBACK"]


def sequence_native_definition(
    conn: duckdb.DuckDBPyConnection, schema: str, name: str,
) -> str:
    """The CREATE SEQUENCE statement DuckDB's catalog holds for one sequence.

    A metadata primitive: the server's own definition, retrieved from
    ``duckdb_sequences()`` -- never composed here. Empty when there is none.
    """
    rows = fetch_rows(
        conn,
        "SELECT sql FROM duckdb_sequences() "
        "WHERE schema_name = :schema AND sequence_name = :name",
        {"schema": schema, "name": name},
    )
    return str(rows[0]["sql"]) if rows else ""


def sequence_definition(conn: duckdb.DuckDBPyConnection, schema: str, name: str) -> str:
    """One sequence's definition: the statement DuckDB's server holds, ended with a semicolon.

    Empty when the catalog holds no such sequence.
    """
    definition = sequence_native_definition(conn, schema, name).rstrip()
    if not definition:
        return ""
    return definition if definition.endswith(";") else definition + ";"


def file_source_expression(file_path: Path | str) -> str:
    """Return the DuckDB source expression that reads ``file_path``.

    The reader is chosen by extension, matched case-insensitively.

    Raises
    ------
    ConfigError
        If no path is given, or its format has no DuckDB reader.
    """
    text = str(file_path or "").strip()
    if not text:
        raise ConfigError("A file path is required to build a DuckDB query.")

    path = Path(text).expanduser()
    suffix = path.suffix.lower()
    expression = _FILE_SOURCE_EXPRESSIONS.get(suffix)
    if expression is None:
        supported = ", ".join(sorted(_FILE_SOURCE_EXPRESSIONS))
        raise ConfigError(
            f"DuckDB cannot read '{path.name}': {suffix or 'no extension'} is "
            f"not a supported file format. Supported: {supported}."
        )
    return expression.format(literal=_sql_string_literal(str(path)))


def default_file_select_sql(
    file_path: Path | str,
    *,
    record_key: str | None = None,
) -> str:
    """Return the default read-only query for one file.

    This is the statement a surface opens a file on. It is the one place that
    knows a `.parquet` needs read_parquet and a `.jsonl` needs newline-delimited
    JSON settings, so no caller builds file SQL of its own.

    A JSON DOCUMENT holding its rows under a key needs unwrapping, and the
    unwrap is a projection rather than a source -- which is why it is here and
    not in ``file_source_expression``, which still reads no file and still
    answers from the extension alone. Without it,
    ``SELECT * FROM read_json_auto('asset.json')`` over
    ``{"asset": [ ... ]}`` returns ONE row holding the whole array.

    ``max_depth := 2`` is the depth, not ``recursive := true``: one level
    turns the list into rows and each row's object into columns, and stops.
    Recursing further dissolves a nested object into columns of its own,
    which silently disagrees with the records ``JsonDataFile`` produces from the
    same document.

    Parameters
    ----------
    file_path : Path | str
        The file to read. Its extension selects the reader.
    record_key : str | None
        For a JSON document, the key holding the rows. ``None`` means the
        rows need no unwrapping -- every non-JSON format, and a document that
        is itself an array. An EMPTY STRING is a real key, not a sentinel;
        ``{"": [...]}`` is legal JSON. See
        ``rey_lib.files.data_file.keyed.json_record_shape``, which is what
        answers this.

    Returns
    -------
    str
        ``SELECT * FROM <source>``, or the unwrapping form.

    Raises
    ------
    ConfigError
        If no path is given, or its format has no DuckDB reader.
    """
    source = file_source_expression(file_path)
    if record_key is None:
        return f"SELECT * FROM {source}"

    if record_key == "":
        # DuckDB refuses a zero-length delimited identifier outright --
        #   Parser Error: zero-length delimited identifier at or near """"
        # -- so this one key cannot be named. A single-key document yields
        # exactly one column, so COLUMNS(*) reaches it without spelling it.
        #
        # The exception, not the rule: COLUMNS(*) is correct only because of
        # that one-column invariant, which is held in another module. The
        # named form below says which key it unwraps and fails loudly if that
        # is ever wrong, and it is what a reader sees and edits.
        return f"SELECT unnest(COLUMNS(*), max_depth := 2) FROM {source}"

    return (
        f"SELECT unnest({quote_identifier(record_key)}, max_depth := 2) "
        f"FROM {source}"
    )


def load_sql_file(sql_path: Path | str) -> str:
    """
    Return the SQL text of a governed .sql file, unchanged.

    Transformation logic lives in the file, not in this module. The text is
    returned exactly as written — nothing is substituted into it and nothing
    is rewritten. A file that cannot supply SQL fails here rather than
    producing an empty or partial result downstream.

    Parameters
    ----------
    sql_path : Path | str
        Path to the governed .sql file.

    Returns
    -------
    str
        The file's SQL text.

    Raises
    ------
    ConfigError
        If the path does not end in .sql, does not exist, is not a file, or
        contains no SQL.
    """
    path = Path(sql_path).expanduser()
    if path.suffix.lower() != ".sql":
        raise ConfigError(
            f"SQL file '{path}' must use the .sql extension."
        )
    if not path.is_file():
        raise ConfigError(f"SQL file not found: {path}")

    sql_text = read_text_file(path)
    if not sql_text.strip():
        raise ConfigError(f"SQL file is empty: {path}")
    return sql_text


def fetch_sql_rows(
    conn: duckdb.DuckDBPyConnection,
    sql_text: str,
) -> SqlResult:
    """
    Execute SQL text and return its columns and rows.

    Column names and their order come from the query itself, so a caller
    writing the result out reproduces the SELECT list — including aliases —
    without restating it.

    Parameters
    ----------
    conn : duckdb.DuckDBPyConnection
        Open connection.
    sql_text : str
        SQL to execute, unchanged.

    Returns
    -------
    SqlResult
        Column names and result rows.

    Raises
    ------
    DatabaseError
        If DuckDB rejects the SQL or fails while executing it.
    """
    try:
        result  = conn.execute(sql_text)
        columns = [column[0] for column in result.description or []]
        rows    = result.fetchall()
    except duckdb.Error as exc:
        raise DatabaseError(f"SQL execution failed: {_reason(exc)}") from None
    return SqlResult(columns=columns, rows=rows)


# ---------------------------------------------------------------------------
# Private
# ---------------------------------------------------------------------------

def _require_init() -> None:
    """Raise RuntimeError if init_db() has not been called."""
    if _db_path is None:
        raise StateError(
            "duckdb_utils.init_db() must be called before using the database."
        )


def get_current_database(conn: duckdb.DuckDBPyConnection) -> str:
    """Return current DuckDB catalog/database name."""
    row = conn.execute("SELECT current_database()").fetchone()
    return str(row[0]) if row and row[0] else "main"


def object_capabilities(conn: Any) -> dict[str, frozenset[str]]:
    """What DuckDB does with each kind of object: the one statement of it (#3040).

    ``inventory`` is the kinds its inventory emits, in the canonical vocabulary: a kind that is
    not there is one it does not list, and is unsupported where it would otherwise read as an
    object that is not there. ``definition`` is the kinds a definition is given for, and
    ``create`` and ``drop`` the kinds a database object creates and drops by its statement.
    A provider's own statement, not the object model's: coverage is not widened by it.
    """
    listed = frozenset({"schemas", "tables", "views", "sequences"})
    by_operation = {
        "inventory": listed,
        "definition": listed,
        "create": frozenset({"tables"}),
        "drop": frozenset({"tables"}),
    }
    return {
        kind: frozenset(operation for operation, kinds in by_operation.items() if kind in kinds)
        for kind in listed
    }


#: The kinds whose DDL names no other object: a schema, and a sequence (a name and numbers).
_DEPENDENCY_FREE = frozenset({"schema", "sequence"})


def list_database_objects(
    conn: duckdb.DuckDBPyConnection,
    database: str | None = None,
    kinds: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Return exportable DuckDB objects with discoverable dependencies.

    ``kinds`` is the filter the adapter passes for a targeted lookup (#3040); this provider
    answers every kind, and each database object type claims its own entries.

    One catalog only -- ``database`` where given, else the connection's current
    one (backlog 700). A DuckDB connection always sees several catalogs
    (``memory`` or the file, ``system``, ``temp``, and anything attached), and
    unfiltered every one of them answered: ``main`` was listed once per catalog
    and the export refused the duplicates.
    """
    db_name = database or get_current_database(conn)

    rows = conn.execute(
        """
        WITH objects AS (
            SELECT 'schema' AS object_type, schema_name AS schema_name, schema_name AS object_name
            FROM information_schema.schemata
            WHERE catalog_name = $catalog
              AND schema_name NOT IN ('information_schema', 'pg_catalog')

            UNION ALL

            SELECT CASE table_type WHEN 'VIEW' THEN 'view' ELSE 'table' END,
                   table_schema,
                   table_name
            FROM information_schema.tables
            WHERE table_catalog = $catalog
              AND table_schema NOT IN ('information_schema', 'pg_catalog')

            UNION ALL

            -- duckdb_sequences(): DuckDB has no information_schema.sequences
            -- (backlog 697, folded into 695).
            SELECT 'sequence', schema_name, sequence_name
            FROM duckdb_sequences()
            WHERE database_name = $catalog
              AND schema_name NOT IN ('information_schema', 'pg_catalog')
        )
        SELECT object_type, schema_name, object_name
        FROM objects
        ORDER BY object_type, schema_name, object_name
        """,
        {"catalog": db_name},
    ).fetchall()

    return [
        {
            "database": db_name,
            "object_type": str(object_type),
            "schema": str(schema_name),
            "name": str(object_name),
            # Known empty only for what names no other object; a table's and a view's
            # dependencies are not read -- DuckDB records none for a view -- so they are
            # not available, which is not ``[]`` (#3040).
            "dependencies": [] if object_type in _DEPENDENCY_FREE else None,
        }
        for object_type, schema_name, object_name in rows
    ]


# ---------------------------------------------------------------------------
# Paging
#
# One page of a reader's own query, with the size of the whole result beside
# it. Everything dialect-specific lives here; DBAdapter only dispatches.
#
# This is the same capability postgres_utils offers and deliberately not the
# same implementation. Two provider facts decide that:
#
#   * a DuckDB handle is a raw duckdb.DuckDBPyConnection, not a SQLAlchemy one,
#     so the borrowed-connection helper the PostgreSQL path uses does not apply;
#   * a file-querying connection is ':memory:', and a second connect(':memory:')
#     opens a DIFFERENT, EMPTY database. Opening one here would page a database
#     that has never seen the file.
#
# DuckDB's own way to get a second handle on the SAME database is cursor(),
# which shares the catalog and any registered relation. That is what this uses.
# ---------------------------------------------------------------------------

#: The page a caller gets when it names no size, and the largest it may name.
#: The rule is the estate's -- rey_lib.logs.file_hierarchy established it and
#: postgres_utils follows it -- because a page size taken on trust from a caller
#: is an unbounded read wearing a parameter.
_DEFAULT_PAGE_ROWS = 100
_MAX_PAGE_ROWS = 500

#: What the wrapped query is called, so a filter or an order naming a column is
#: unambiguous.
_PAGE_ALIAS = "rey_page"

#: Filter operators, by the name a caller uses. The operator and the identifier
#: are written; every value is bound.
_PAGE_FILTER_OPERATORS: dict[str, str] = {
    "equals": "{column} = ?",
    "notEquals": "{column} <> ?",
    "contains": "CAST({column} AS VARCHAR) ILIKE '%' || ? || '%'",
    "notContains": "CAST({column} AS VARCHAR) NOT ILIKE '%' || ? || '%'",
    "startsWith": "CAST({column} AS VARCHAR) ILIKE ? || '%'",
    "endsWith": "CAST({column} AS VARCHAR) ILIKE '%' || ?",
    "gt": "{column} > ?",
    "gte": "{column} >= ?",
    "lt": "{column} < ?",
    "lte": "{column} <= ?",
}


def _page_identifier(name: str) -> str:
    """Return one identifier, quoted so any column name is safe to write.

    A CSV's header decides these names, so they may contain anything a
    spreadsheet allowed -- a space, a keyword, a quotation mark. Doubling the
    quote makes this total, where a pattern would refuse legitimate headers.
    """
    return '"' + str(name).replace('"', '""') + '"'


def _validated_page_bounds(offset: int, limit: int) -> tuple[int, int]:
    """Return the page bounds, refused rather than clamped when out of range."""
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise DatabaseError("offset must be a nonnegative integer.")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise DatabaseError("limit must be a positive integer.")
    if limit > _MAX_PAGE_ROWS:
        raise DatabaseError(f"limit must not exceed {_MAX_PAGE_ROWS}.")
    return offset, limit


def _page_wrapped(sql_text: str) -> str:
    """Return the reader's query as a subquery this module can build on."""
    inner = str(sql_text or "").strip().rstrip(";").strip()
    if not inner:
        raise DatabaseError("SQL text is required.")
    return f"({inner}) AS {_PAGE_ALIAS}"


def _page_filters(
    filters: Optional[list[dict[str, Any]]],
) -> tuple[str, list[Any]]:
    """Return the WHERE clause and the values it binds.

    A filter with a ``path`` (#1143) addresses the value nested at those keys
    inside the column: the keys are bound as one JSON path, never written, and
    the nested value is compared as its text.
    """
    if not filters:
        return "", []
    clauses: list[str] = []
    values: list[Any] = []
    for one in filters:
        column = str(one.get("column") or "").strip()
        operator = str(one.get("operator") or "equals").strip()
        if not column:
            raise DatabaseError("A filter must name a column.")
        template = _PAGE_FILTER_OPERATORS.get(operator)
        if template is None:
            raise DatabaseError(
                f"Unknown filter operator '{operator}'. "
                f"Known operators: {sorted(_PAGE_FILTER_OPERATORS)}."
            )
        path = _page_filter_path(one)
        if path:
            # The path's placeholder precedes the value's in every template:
            # each one writes its column before its value.
            clauses.append(template.format(
                column=f"json_extract_string({_page_identifier(column)}, ?)"))
            values.append(_page_json_path(path))
            values.append(_page_nested_value_text(one.get("value")))
        else:
            clauses.append(template.format(column=_page_identifier(column)))
            values.append(one.get("value"))
    return "\nWHERE  " + "\n   AND ".join(clauses), values


def _page_filter_path(one: dict[str, Any]) -> tuple[str, ...]:
    """The keys a filter's ``path`` names, or none when it names none.

    Raises:
        DatabaseError: When the path is not a list of non-empty keys.
    """
    path = one.get("path")
    if path is None:
        return ()
    if (not isinstance(path, (list, tuple)) or not path
            or not all(isinstance(key, str) and key for key in path)):
        raise DatabaseError("A filter's path must be a list of non-empty keys.")
    return tuple(path)


def _page_json_path(path: tuple[str, ...]) -> str:
    """The JSON path of these keys, each quoted so any key is one member name."""
    return "$" + "".join(
        '."' + key.replace("\\", "\\\\").replace('"', '\\"') + '"' for key in path
    )


def _page_nested_value_text(value: Any) -> Any:
    """A filter value as the text a nested value is compared with.

    A string is compared as itself; any other value as its JSON text, which is
    how a nested number or boolean reads as text. None stays None.
    """
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value)


def _page_order(order_by: Optional[list[dict[str, Any]]]) -> str:
    """Return the ORDER BY clause, or nothing when no order was named.

    No order is left alone rather than invented: imposing one would discard an
    ORDER BY the reader's own query already carried.
    """
    if not order_by:
        return ""
    terms: list[str] = []
    for one in order_by:
        column = str(one.get("column") or "").strip()
        if not column:
            raise DatabaseError("An ordering must name a column.")
        descending = str(one.get("direction") or "asc").lower() == "desc"
        terms.append(f"{_page_identifier(column)} {'DESC' if descending else 'ASC'}")
    return "\nORDER BY " + ", ".join(terms)


def _refuse_unpageable(handle: duckdb.DuckDBPyConnection, wrapped: str) -> None:
    """Decline here, before the reader's statement has been executed.

    DuckDB decides, not a keyword scan: EXPLAIN plans the wrapped query and
    executes none of it, so a statement that cannot be read as a subquery -- a
    batch, a definition, a call -- fails to parse and is declined without
    having run.

    The ordering is the contract, not a preference. A declination is answered
    by executing the same statement again on the eager path, and the statement
    is the reader's own, so one raised after execution had begun would apply it
    twice.
    """
    from rey_lib.errors.error_utils import UnsupportedDatabaseCapabilityError

    try:
        handle.execute(f"EXPLAIN SELECT 1 FROM {wrapped}")
    except duckdb.Error as exc:
        raise UnsupportedDatabaseCapabilityError(
            "This statement cannot be paged: it is not a query that can be "
            f"read as a subquery. {_reason(exc)}"
        ) from None


#: The DuckDB type whose values are structured documents, as its cursor
#: description names it. A nested STRUCT or LIST -- which ``read_json_auto``
#: infers for objects in a file -- is not stated: only the JSON type is.
_DOCUMENT_TYPE_NAMES = frozenset({"JSON"})

#: The most rows one page may hold where a column is a document.
_DOCUMENT_PAGE_SIZE = 50


def _column_kinds(description: Any) -> dict[str, str]:
    """The neutral kind of each column this driver's types can state.

    Only ``"document"`` is stated; every other column is left unstated.
    """
    return {
        str(column[0]): "document"
        for column in description or []
        if len(column) > 1 and str(column[1]) in _DOCUMENT_TYPE_NAMES
    }


def execute_page(
    conn: duckdb.DuckDBPyConnection,
    sql_text: str,
    *,
    offset: int,
    limit: int,
    order_by: Optional[list[dict[str, Any]]] = None,
    filters: Optional[list[dict[str, Any]]] = None,
    read_only: bool = False,
) -> Any:
    """Return one page of a query. **No total: this provider does not count.**

    Counting rows in a file means parsing the file. This used to run a
    ``count(*)`` beside every page, so opening a large JSON meant parsing it
    twice per page and the Console stopped responding. A total is worth having
    where it is cheap; here it is the most expensive thing on the path.

    So ``total_row_count`` is None -- unknown, never zero -- and continuation is
    answered by reading one row past the page. If that row is there, another
    page follows.

    **This bounds what is returned, not what is read.** ``LIMIT`` caps result
    rows; how much of the file DuckDB must inspect to produce them is its own
    affair, and a filter, an ordering or schema inference can still make it read
    far more, up to all of it. What is removed here is the guaranteed whole-file
    parse, not the cost of the read itself.

    Both statements run on a handle from ``conn.cursor()``: DuckDB's own way to
    get a second handle on the same database, catalog and registered relations
    included. Opening another connection would be wrong rather than merely
    wasteful, because a file-querying connection is ``:memory:`` and a second
    one of those is a different, empty database.

    Args:
        conn: Open DuckDB connection.
        sql_text: The query to page, exactly as the reader wrote it.
        offset: Where the page starts.
        limit: The most rows the page may hold.
        order_by: Column/direction mappings, or None to leave the query's own
            ordering alone.
        filters: Column/operator/value mappings, or None.

    Returns:
        One ``PageResult`` whose ``total_row_count`` is None and whose
        ``next_offset`` is set when a further page exists.

    Raises:
        UnsupportedDatabaseCapabilityError: If this statement cannot be paged.
            Raised before the statement is executed, never after.
        DatabaseError: If the bounds are invalid, or execution failed.
    """
    if read_only:
        # Read-only paging is PostgreSQL's (#1685): refused here, before anything runs.
        raise UnsupportedDatabaseCapabilityError(
            "Read-only paging is not supported for duckdb."
        )
    from rey_lib.db.database_query import PageResult

    offset, limit = _validated_page_bounds(offset, limit)
    wrapped = _page_wrapped(sql_text)
    where, bound = _page_filters(filters)
    order = _page_order(order_by)

    handle = conn.cursor()
    try:
        # Declined here or not at all. Nothing below this line may raise
        # UnsupportedDatabaseCapabilityError.
        _refuse_unpageable(handle, wrapped)
        try:
            # DESCRIBED BEFORE IT IS PAGED, so a page holding a document is
            # bounded before any of its rows are fetched.
            described = handle.execute(f"SELECT * FROM {wrapped}{where} LIMIT 0", bound or None)
            kinds = _column_kinds(described.description)
            if kinds:
                limit = min(limit, _DOCUMENT_PAGE_SIZE)
            # One row beyond the page. Its existence is the whole continuation
            # signal: it says another page follows without anyone counting the
            # rows that make it up.
            #
            # offset and limit are written in rather than bound -- they are
            # integers this module validated, so there is nothing to bind
            # against, and a page with no filter then carries no parameters.
            paged = handle.execute(
                f"SELECT * FROM {wrapped}{where}{order}"
                f"\nLIMIT {limit + 1:d} OFFSET {offset:d}",
                bound or None,
            )
            columns = [column[0] for column in paged.description or []]
            fetched = paged.fetchall()
        except duckdb.Error as exc:
            raise DatabaseError(f"The page could not be read: {_reason(exc)}") from None
    finally:
        handle.close()

    has_more = len(fetched) > limit
    rows = [dict(zip(columns, row)) for row in fetched[:limit]]
    return PageResult(
        columns=columns,
        rows=rows,
        # Not counted. Over a file that is a full parse, and it would be paid on
        # every page -- which is what made opening a large one hang. None is
        # unknown, and the surfaces above say so rather than showing a number
        # they would have had to invent.
        total_row_count=None,
        offset=offset,
        limit=limit,
        next_offset=offset + limit if has_more else None,
        column_kinds=kinds,
        max_page_size=_DOCUMENT_PAGE_SIZE if kinds else None,
    )
