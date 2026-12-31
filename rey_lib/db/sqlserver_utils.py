"""
Generic SQL Server connection and query execution layer.

Owns all SQL Server connections, query execution, transaction handling,
and bulk loading. No raw pyodbc calls are permitted outside this module.

Connection details are passed as a Namespace object resolved from ctx at
call time — this module has no knowledge of ctx structure or application
config layout. The caller is responsible for resolving the correct
connection from ctx and passing it here.

Windows Authentication is used when db_cfg.user is absent or empty.
SQL Server Authentication is used otherwise. Passwords must be injected
from the environment by this module before get_connection() connects —
they are never read from YAML.

Bulk inserts use fast_executemany=True on the pyodbc cursor, which
batches all rows into a single server round-trip. This provides
significantly better throughput than row-by-row execution without
requiring bcp.exe or filesystem access from SQL Server.

All named queries must be defined in .sql files loaded via init_db().
String-formatted SQL is forbidden — parameterized execution only.

Public API
----------
init_db(sql_dir)
    Preload all .sql files from sql_dir. Call once at startup.
get_connection(db_cfg)
    Return an open pyodbc connection with retry and explicit timeout.
execute(conn, sql_name, params)
    Execute a named SQL file. Return the open cursor.
fetch(conn, sql_name, params)
    Execute and return all rows as list[dict[str, Any]].
bulk_insert(conn, schema, table, rows, columns)
    Insert a list of row dicts into any table using fast_executemany.
load_sql(name)
    Return the preloaded SQL string for a named query.
fetch_rows(conn, sql_text, params)
    Run one read query with named :name parameters and return its rows.
is_truncation_error(exc)
    Return True when exc is the SQL Server truncation error (8152) — the
    caller decides what remediation (proc / SQL) to run, driven by
    config.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Optional

import pyodbc

from rey_lib.errors.error_utils import AppError, DatabaseError, ConfigError
from rey_lib.errors.error_utils import UnsupportedDatabaseCapabilityError
from rey_lib.logs import AppLogger
from rey_lib.secrets import SecretResolver
from rey_lib.errors.error_utils import StateError

__all__ = [
    "init_db",
    "get_connection",
    "get_current_database",
    "list_database_objects",
    "execute",
    "fetch",
    "bulk_insert",
    "insert",
    "update",
    "delete",
    "load_sql",
    "fetch_rows",
    "is_truncation_error",
]

_logger = AppLogger(__name__)


def _reason(exc: BaseException) -> str:
    """A driver failure as its class and SQLSTATE (#1357).

    pyodbc carries the SQLSTATE first and the server's message second; the
    message can quote the value that failed, so it is not kept.
    """
    if isinstance(exc, AppError):
        # Already rey_lib's own governed message, not the driver's.
        return str(exc)
    args = getattr(exc, "args", ())
    state = args[0] if args and isinstance(args[0], str) and len(args[0]) == 5 else None
    return f"{type(exc).__name__}; SQLSTATE {state}" if state else type(exc).__name__

# ---------------------------------------------------------------------------
# Neutral → SQL Server type map
#
# Callers may pass backend-neutral type names (e.g. 'TEXT', 'TIMESTAMP').
# Anything not in this map is used as-is, so native SQL Server types
# (e.g. 'NVARCHAR(150)') already produced by _build_column_defs continue
# to work without change.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Module-level state — set once at startup by init_db()
# ---------------------------------------------------------------------------

# Unset until init_db() is called — raises clearly if called too early.
_sql_dir: Path | None = None
_SQL: dict[str, str]  = {}

# Retry settings for connection attempts.
_MAX_CONNECT_ATTEMPTS: int   = 3
_CONNECT_BACKOFF_BASE: float = 1.0   # seconds; doubles on each retry

# SQL Server error code for string truncation.
_TRUNCATION_ERROR: int = 8152


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def init_db(sql_dir: Path) -> None:
    """
    Set the SQL directory and preload all .sql files.

    Must be called once at application startup before any call to
    get_connection() or execute(). Calling again replaces existing
    state — safe to use in tests.

    Parameters
    ----------
    sql_dir : Path
        Directory containing .sql files. All *.sql files are loaded
        immediately. Fails fast if the directory does not exist.

    Raises
    ------
    FileNotFoundError
        If sql_dir does not exist on disk.
    """
    global _sql_dir, _SQL

    sql_dir = Path(sql_dir).resolve()
    if not sql_dir.exists():
        raise FileNotFoundError(
            f"SQL directory not found: {sql_dir}\n"
            f"Expected a directory containing *.sql files."
        )

    _sql_dir = sql_dir
    _SQL     = {
        p.stem: p.read_text(encoding="utf-8")
        for p in sorted(sql_dir.glob("*.sql"))
    }

    _logger.debug(
        "sqlserver_utils initialised — sql_dir: %s (%d file(s) loaded)",
        sql_dir,
        len(_SQL),
    )


def get_connection(db_cfg: Any, *, ctx: Any = None) -> pyodbc.Connection:
    """
    Return an open pyodbc connection built from a db_cfg Namespace.

    Retries up to _MAX_CONNECT_ATTEMPTS times with exponential backoff.
    Uses Windows Authentication when db_cfg.user is absent or empty;
    SQL Server Authentication otherwise.

    The connection is returned with autocommit=False. The caller is
    responsible for commit() and rollback(). Always close the connection
    explicitly or use it as a context manager.

    Parameters
    ----------
    db_cfg : Any
        Namespace for a single database connection. Expected attributes:
            host      str   — server hostname or (local)
            database  str   — target database name
            driver    str   — ODBC driver name
            port      int   — SQL Server port (default 1433)
            timeout   int   — login timeout in seconds (default 30)
            user      str   — optional; omit for Windows Authentication
            password  str   — optional; may name an environment variable
    ctx : Any
        Application context, needed only to read a credential that names an
        environment variable. Windows Authentication needs none.

    Returns
    -------
    pyodbc.Connection
        Open connection with autocommit disabled.

    Raises
    ------
    DatabaseError
        If all connection attempts are exhausted.
    """
    conn_str = _build_connection_string(db_cfg, ctx=ctx)
    timeout  = int(getattr(db_cfg, "timeout", 30))
    return _connect_with_retry(conn_str, timeout)


def execute(
    conn: pyodbc.Connection,
    sql_name: str,
    params: Optional[list[Any]] = None,
) -> pyodbc.Cursor:
    """
    Execute a named SQL query and return the open cursor.

    The caller is responsible for reading results, closing the cursor,
    and managing the transaction. The cursor is not auto-closed so that
    the caller can inspect rowcount or iterate results.

    Parameters
    ----------
    conn : pyodbc.Connection
        Open pyodbc connection.
    sql_name : str
        SQL filename stem without .sql extension
        (e.g. 'insert_file_log_staging').
    params : Optional[list[Any]]
        Positional parameters bound via parameterized execution.
        Never use string formatting to inject values.

    Returns
    -------
    pyodbc.Cursor
        Executed cursor. Caller must close it when done.

    Raises
    ------
    KeyError
        If sql_name is not found in the loaded SQL dict.
    DatabaseError
        If execution fails.
    """
    sql = load_sql(sql_name)
    return _run_cursor(conn, sql, params, error_context=f"Query '{sql_name}'")


def fetch(
    conn: pyodbc.Connection,
    sql_name: str,
    params: Optional[list[Any]] = None,
) -> list[dict[str, Any]]:
    """
    Execute a named SQL query and return all rows as a list of dicts.

    Column names are taken from cursor.description. Each row is returned
    as {column_name: value}. The cursor is closed before returning.

    Parameters
    ----------
    conn : pyodbc.Connection
        Open pyodbc connection.
    sql_name : str
        SQL filename stem without .sql extension.
    params : Optional[list[Any]]
        Positional parameters.

    Returns
    -------
    list[dict[str, Any]]
        All result rows as dicts. Empty list if no rows matched.

    Raises
    ------
    KeyError
        If sql_name is not found in the loaded SQL dict.
    DatabaseError
        If execution or result fetching fails.
    """
    cursor = execute(conn, sql_name, params)
    try:
        return _cursor_to_dicts(cursor)
    finally:
        cursor.close()


def bulk_insert(
	conn: pyodbc.Connection,
	schema: str,
	table: str,
	rows: list[dict[str, Any]],
	columns: list[str],
) -> tuple[Any, Any, int]:
	"""
	Built here -- the text, its value rows and their count as one batch -- and
	executed by this provider's execute_statements with fast_executemany,
	through ``DatabaseQuery.run`` (#1688).

	Insert a list of row dicts into any table using fast_executemany.

	All rows are inserted in a single server round-trip. The caller is
	responsible for commit() and rollback() — this function does not
	commit. On failure the exception is raised and the caller must
	rollback to leave the table in a consistent state.

	Column order is determined by the columns parameter — values are
	extracted from each row dict in that order. This decouples the
	dict key order from the INSERT column list.
	"""
	if not rows:
		_logger.debug(
			"bulk_insert: no rows to insert into %s.%s",
			schema,
			table,
		)
		return None, [], 0

	col_list = ", ".join(columns)
	placeholders = ", ".join("?" * len(columns))

	sql = (
		f"INSERT INTO {schema}.{table} ({col_list}) "
		f"VALUES ({placeholders})"
	)

	value_rows = _prepare_bulk_insert_rows(rows, columns)
	return sql, value_rows, len(value_rows)
          

#: How many result sets are collected from one execution, as the shared path collects.
_MAX_RESULT_SETS = 256


def execute_statements(
	conn: pyodbc.Connection,
	sql_text: str,
	*,
	params: Any = None,
	limit: int | None = 1_000,
	result_mode: str = "dataset_result",
	commit: bool = False,
	inserted_key: bool = False,
	batch_size: int | None = None,
) -> list[Any]:
	"""Execute on the caller's pyodbc connection, as the shared DBAPI path did (#1688).

	SQL Server's own execution so that its native bulk path -- ``fast_executemany``
	-- stays in this provider: with ``batch_size`` the text runs once per batch of
	``params`` rows through ``executemany`` and nothing is collected. Otherwise one
	``execute``, with positional values where given, and every result it exposes
	(``nextset``), at most ``limit`` rows each, up to the same ceiling. It does not
	commit. Named parameters, ``scalar_result``, ``no_return`` without a batch and
	``commit`` are declined before anything runs, as on the shared path.
	``inserted_key`` needs nothing more: the insert text returns the key
	(``OUTPUT INSERTED``).
	"""
	from dataclasses import replace

	from rey_lib.db.database_query import StatementResult

	named = isinstance(params, dict) and bool(params)
	batched = batch_size is not None
	if (named or commit or result_mode == "scalar_result"
			or (result_mode == "no_return") != batched):
		raise UnsupportedDatabaseCapabilityError(
			"sqlserver_utils: named parameters, scalar_result, commit and no_return without "
			"a batch are not executed by execute_statements; nothing was executed."
		)
	cursor = conn.cursor()
	try:
		if batched:
			cursor.fast_executemany = True
			rows = list(params or [])
			size = max(1, int(batch_size))
			for start in range(0, len(rows), size):
				cursor.executemany(sql_text, rows[start:start + size])
			_logger.debug("bulk execution: %d row(s)", len(rows))
			return []
		if params:
			cursor.execute(sql_text, list(params))
		else:
			cursor.execute(sql_text)
		collected: list[Any] = []
		while _next_result(cursor) if collected else True:
			description = cursor.description or []
			columns = [str(column[0]) for column in description]
			values = (cursor.fetchall() if limit is None
					  else cursor.fetchmany(max(1, int(limit)))) if columns else []
			count = _counted_rows(cursor)
			collected.append(StatementResult(
				columns=columns, rows=[dict(zip(columns, row)) for row in values],
				row_count=count,
			))
			if len(collected) >= _MAX_RESULT_SETS:
				if _next_result(cursor):
					collected[-1] = replace(collected[-1], collection_truncated=True)
					_logger.warning(
						"sqlserver_utils: results beyond %s from one execution were not "
						"collected; the execution completed", _MAX_RESULT_SETS,
					)
				break
		return collected
	except pyodbc.Error as exc:
		# Propagated, so not reported here: the AppError boundary reports it
		# once (rule 79). Row values are never logged.
		raise DatabaseError(f"sqlserver_utils: execution failed: {_reason(exc)}") from None
	finally:
		cursor.close()


def _next_result(cursor: Any) -> bool:
	"""Whether the cursor moved to another result set, as the shared path asks."""
	nextset = getattr(cursor, "nextset", None)
	return bool(nextset()) if callable(nextset) else False


def _counted_rows(cursor: Any) -> int | None:
	"""What the driver said it affected, or None where it said nothing useful."""
	try:
		count = int(getattr(cursor, "rowcount", None))
	except (TypeError, ValueError):
		return None
	return None if count < 0 else count


def _bound_value(value: Any) -> Any:
	"""A value as this provider binds it: a mapping or list travels as JSON text."""
	if isinstance(value, (dict, list)):
		import json

		return json.dumps(value, default=str)
	return value


def _single_primary_key(conn: pyodbc.Connection, schema: str, table: str) -> str:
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


def insert(conn: pyodbc.Connection, schema: str, table: str, row: dict[str, Any]) -> tuple[Any, Any]:
	"""Insert one row into a table with one primary-key column; that row's key value.

	Built here and executed by the table through ``DatabaseQuery.run``
	(#1687): the answer is the statement and its parameters.

	The primary key is read from this provider's schema metadata, and the row's
	value of it comes back from the insert itself (``OUTPUT INSERTED``). Every
	value is a bound parameter; a mapping or list is bound as JSON text. It does
	not commit.

	Raises:
		DatabaseError: If the table has no single-column primary key or the insert fails.
	"""
	key = _single_primary_key(conn, schema, table)
	columns = list(row)
	target = f"{quote_identifier(schema)}.{quote_identifier(table)}"
	listed = ", ".join(quote_identifier(name) for name in columns)
	placeholders = ", ".join("?" for _ in columns)
	sql = (
		f"INSERT INTO {target} ({listed}) "
		f"OUTPUT INSERTED.{quote_identifier(key)} VALUES ({placeholders})"
	)
	return sql, [_bound_value(row[name]) for name in columns]


def update(
	conn: pyodbc.Connection,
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


def delete(conn: pyodbc.Connection, schema: str, table: str, criteria: dict[str, Any]) -> tuple[Any, Any]:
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


def get_table_columns(conn: Any, schema: str, table: str) -> list[str]:
	"""
	Return SQL Server table columns in ordinal order.

	``schema`` may be either:
	- schema
	- database.schema
	"""

	database_name = None
	schema_name = schema

	if "." in schema:
		parts = schema.split(".", 1)

		database_name = parts[0]
		schema_name = parts[1]

	if database_name:
		sql = f"""
			SELECT
				column_name
			FROM {database_name}.information_schema.columns
			WHERE table_schema = ?
				AND table_name = ?
			ORDER BY ordinal_position
		"""
	else:
		sql = """
			SELECT
				column_name
			FROM information_schema.columns
			WHERE table_schema = ?
				AND table_name = ?
			ORDER BY ordinal_position
		"""

	cur = conn.cursor()

	cur.execute(sql, schema_name, table)

	return [row[0] for row in cur.fetchall()]


def quote_identifier(value: str) -> str:
	return "[" + value.replace("]", "]]") + "]"


#: A named ``:name`` parameter -- never a ``::`` cast or part of a word.
_NAMED_PARAMETER = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")


def fetch_rows(
	conn: pyodbc.Connection, sql_text: str, params: dict[str, Any],
) -> list[dict[str, Any]]:
	"""Run one read query with named ``:name`` parameters and return its rows.

	A connector primitive: the statement is the caller's, and binding is this
	driver's -- pyodbc takes positional ``?`` markers, so each ``:name`` becomes
	one, bound in the order it appears. Values are always bound, never
	interpolated. It does NOT commit.

	Raises:
		DatabaseError: If a named parameter has no value, or the query fails.
	"""
	ordered: list[Any] = []

	def positional(match: re.Match) -> str:
		name = match.group(1)
		if name not in params:
			raise DatabaseError(f"fetch_rows: no value for parameter ':{name}'.")
		ordered.append(params[name])
		return "?"

	statement = _NAMED_PARAMETER.sub(positional, sql_text)
	try:
		cursor = conn.cursor()
		try:
			cursor.execute(statement, ordered)
			names = [column[0] for column in cursor.description or []]
			return [dict(zip(names, row)) for row in cursor.fetchall()]
		finally:
			cursor.close()
	except pyodbc.Error as exc:
		raise DatabaseError(f"fetch_rows failed: {_reason(exc)}") from None


def _database_prefix(database_name: str) -> str:
	"""``[database].`` before a catalog view, or nothing for the connected database.

	The same qualification ``table_exists`` writes for a named database. An
	identifier cannot be bound, so it is quoted here instead (backlog 727).
	"""
	return f"{quote_identifier(database_name)}." if database_name else ""


def table_column_catalog(
	conn: pyodbc.Connection, schema: str, table: str, *, database_name: str = "",
) -> list[dict[str, Any]] | None:
	"""One table's or view's columns as SQL Server's catalog states them, in column order.

	A ``database_name`` names the database whose catalog is read -- the one a
	table in another database on this server sits in (backlog 727); empty
	reads the connected database.

	A metadata primitive: what the server says, not DDL. Each type is the
	declaration SQL Server uses for it, parameters included. ``None`` when the
	catalog returns no column: a table or view has at least one, so none means
	it is absent or not visible to this login -- the columns are not available,
	which is not the same as there being none (#3040).

	Returns:
		``{"name", "type", "default", "nullable"}`` per column, or ``None``.
	"""
	db = _database_prefix(database_name)
	rows = fetch_rows(
		conn,
		"SELECT c.name AS name, ty.name AS type_name, c.max_length AS max_length, "
		"c.precision AS precision, c.scale AS scale, c.is_nullable AS is_nullable, "
		"dc.definition AS default_value "
		f"FROM {db}sys.columns c "
		f"JOIN {db}sys.types ty ON ty.user_type_id = c.user_type_id "
		f"LEFT JOIN {db}sys.default_constraints dc ON dc.object_id = c.default_object_id "
		f"JOIN {db}sys.objects o ON o.object_id = c.object_id AND o.type IN ('U', 'V') "
		f"JOIN {db}sys.schemas s ON s.schema_id = o.schema_id "
		"WHERE s.name = :schema AND o.name = :table "
		"ORDER BY c.column_id",
		{"schema": schema, "table": table},
	)
	if not rows:
		return None
	return [
		{
			"name": str(row["name"]),
			"type": _sqlserver_column_type(
				row["type_name"], row["max_length"], row["precision"], row["scale"],
			),
			"default": row["default_value"] or None,
			"nullable": bool(row["is_nullable"]),
		}
		for row in rows
	]


def schema_metadata(
	conn: pyodbc.Connection, schema: str, *, database_name: str = "",
    table: str = "",
) -> dict[str, Any]:
	"""The schema's structure facts, in the shape every provider answers (backlog 725).

	A ``database_name`` names the database whose catalog is read -- the one a
	table in another database on this server sits in (backlog 727); empty
	reads the connected database.

	A metadata primitive, from SQL Server's own catalog views: tables with their
	primary key, foreign keys, indexes (other than a key's or unique
	constraint's backing index), unique and check constraints; views by name.
	No column facts and no view definitions; nothing here constructs a database
	object.
	"""
	db = _database_prefix(database_name)
	where = {"schema": schema, **({"table": table} if table else {})}
	only = " AND t.name = :table" if table else ""
	tables: dict[str, dict[str, Any]] = {
		str(row["name"]): {
			"name": str(row["name"]), "primary_key": {}, "foreign_keys": [], "indexes": [],
			"unique_constraints": [], "check_constraints": [],
		}
		for row in fetch_rows(
			conn,
			f"SELECT t.name AS name FROM {db}sys.tables t JOIN {db}sys.schemas s "
			f"ON s.schema_id = t.schema_id WHERE s.name = :schema{only} ORDER BY t.name",
			where,
		)
	}
	keys: dict[tuple[str, str], dict[str, Any]] = {}
	for row in fetch_rows(
		conn,
		"SELECT t.name AS table_name, k.name AS key_name, k.type AS key_type, "
		f"c.name AS column_name FROM {db}sys.key_constraints k "
		f"JOIN {db}sys.tables t ON t.object_id = k.parent_object_id "
		f"JOIN {db}sys.schemas s ON s.schema_id = t.schema_id "
		f"JOIN {db}sys.index_columns ic ON ic.object_id = k.parent_object_id "
		"AND ic.index_id = k.unique_index_id "
		f"JOIN {db}sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
		f"WHERE s.name = :schema{only} ORDER BY t.name, k.name, ic.key_ordinal",
		where,
	):
		table = tables.get(str(row["table_name"]))
		if table is None:
			continue
		key = keys.get((table["name"], str(row["key_name"])))
		if key is None:
			if str(row["key_type"]).strip() == "PK":
				key = table["primary_key"] = {"name": row["key_name"], "constrained_columns": []}
			else:
				key = {"name": row["key_name"], "column_names": []}
				table["unique_constraints"].append(key)
			keys[(table["name"], str(row["key_name"]))] = key
		key.get("constrained_columns", key.get("column_names")).append(str(row["column_name"]))
	foreign: dict[tuple[str, str], dict[str, Any]] = {}
	for row in fetch_rows(
		conn,
		"SELECT t.name AS table_name, fk.name AS fk_name, pc.name AS column_name, "
		"rs.name AS referred_schema, rt.name AS referred_table, rc.name AS referred_column "
		f"FROM {db}sys.foreign_keys fk "
		f"JOIN {db}sys.tables t ON t.object_id = fk.parent_object_id "
		f"JOIN {db}sys.schemas s ON s.schema_id = t.schema_id "
		f"JOIN {db}sys.foreign_key_columns fkc ON fkc.constraint_object_id = fk.object_id "
		f"JOIN {db}sys.columns pc ON pc.object_id = fkc.parent_object_id "
		"AND pc.column_id = fkc.parent_column_id "
		f"JOIN {db}sys.tables rt ON rt.object_id = fkc.referenced_object_id "
		f"JOIN {db}sys.schemas rs ON rs.schema_id = rt.schema_id "
		f"JOIN {db}sys.columns rc ON rc.object_id = fkc.referenced_object_id "
		"AND rc.column_id = fkc.referenced_column_id "
		f"WHERE s.name = :schema{only} ORDER BY t.name, fk.name, fkc.constraint_column_id",
		where,
	):
		table = tables.get(str(row["table_name"]))
		if table is None:
			continue
		fk = foreign.get((table["name"], str(row["fk_name"])))
		if fk is None:
			fk = {"name": row["fk_name"], "constrained_columns": [],
				"referred_schema": row["referred_schema"],
				"referred_table": row["referred_table"], "referred_columns": []}
			table["foreign_keys"].append(fk)
			foreign[(table["name"], str(row["fk_name"]))] = fk
		fk["constrained_columns"].append(str(row["column_name"]))
		fk["referred_columns"].append(str(row["referred_column"]))
	indexes: dict[tuple[str, str], dict[str, Any]] = {}
	for row in fetch_rows(
		conn,
		"SELECT t.name AS table_name, i.name AS index_name, i.is_unique AS is_unique, "
		f"c.name AS column_name FROM {db}sys.indexes i "
		f"JOIN {db}sys.tables t ON t.object_id = i.object_id "
		f"JOIN {db}sys.schemas s ON s.schema_id = t.schema_id "
		f"JOIN {db}sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
		f"JOIN {db}sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
		f"WHERE s.name = :schema{only} AND i.name IS NOT NULL AND i.type > 0 "
		"AND i.is_primary_key = 0 AND i.is_unique_constraint = 0 AND ic.key_ordinal > 0 "
		"ORDER BY t.name, i.name, ic.key_ordinal",
		where,
	):
		table = tables.get(str(row["table_name"]))
		if table is None:
			continue
		index = indexes.get((table["name"], str(row["index_name"])))
		if index is None:
			index = {"name": row["index_name"], "column_names": [],
				"unique": bool(row["is_unique"])}
			table["indexes"].append(index)
			indexes[(table["name"], str(row["index_name"]))] = index
		index["column_names"].append(str(row["column_name"]))
	for row in fetch_rows(
		conn,
		f"SELECT t.name AS table_name, cc.name AS check_name FROM {db}sys.check_constraints cc "
		f"JOIN {db}sys.tables t ON t.object_id = cc.parent_object_id "
		f"JOIN {db}sys.schemas s ON s.schema_id = t.schema_id "
		f"WHERE s.name = :schema{only} ORDER BY t.name, cc.name",
		where,
	):
		table = tables.get(str(row["table_name"]))
		if table is not None:
			table["check_constraints"].append({"name": row["check_name"]})
	views = [] if only else [{"name": str(row["name"])} for row in fetch_rows(
		conn,
		f"SELECT v.name AS name FROM {db}sys.views v JOIN {db}sys.schemas s "
		f"ON s.schema_id = v.schema_id WHERE s.name = :schema{only} ORDER BY v.name",
		where,
	)]
	return {"tables": list(tables.values()), "views": views}


def table_exists(conn: pyodbc.Connection, catalog: str, schema: str, table: str) -> bool:
	"""Whether information_schema.tables holds a row for this schema and name.

	A metadata primitive (backlog 698): the provider's catalog answer only --
	what "exists" means is DatabaseTable's. A ``catalog`` names the database
	whose own information_schema is asked.
	"""
	prefix = f"{quote_identifier(catalog)}." if catalog else ""
	return bool(fetch_rows(
		conn,
		f"SELECT 1 AS present FROM {prefix}information_schema.tables "
		"WHERE table_schema = :schema AND table_name = :table",
		{"schema": schema, "table": table},
	))


def schema_definition(conn: pyodbc.Connection, schema: str) -> str:
	"""One schema's own definition: made where it is not already there.

	SQL Server has no ``IF NOT EXISTS`` for a schema, and a schema must be the only
	statement of its batch, so it is made inside a guarded dynamic statement.
	"""
	literal = schema.replace("'", "''")
	creation = f"CREATE SCHEMA {quote_identifier(schema)}".replace("'", "''")
	return f"IF SCHEMA_ID(N'{literal}') IS NULL EXEC('{creation}');"


def stored_source_definition(conn: pyodbc.Connection, definition: str) -> str:
	"""A stored source, ended with the batch separator as SQL Server's script is."""
	return definition + "\nGO"


# What a table's creation statement creates besides the table, as SQL Server states it.
_CREATION_INCLUDES: dict[str, bool] = {"constraints": False, "indexes": False}


def table_creation_includes(conn: pyodbc.Connection, what: str) -> bool:
	"""Whether a table's creation also creates its ``constraints`` or ``indexes``.

	Raises:
		DatabaseError: When ``what`` is neither.
	"""
	if what not in _CREATION_INCLUDES:
		raise DatabaseError(
			f"whether a sqlserver table's creation includes its {what} is not stated")
	return _CREATION_INCLUDES[what]


def commits_table_ddl(conn: pyodbc.Connection) -> bool:
	"""Whether a table's DDL commits as it runs: SQL Server's is committed as a unit."""
	return True


def widen_column_statement(
	conn: pyodbc.Connection, table: str, column: str, new_type: str,
) -> str:
	"""The statement that changes one column of ``table`` to a wider type, in SQL Server's form."""
	return f"ALTER TABLE {table} ALTER COLUMN {quote_identifier(column)} {new_type} NULL"


def create_table_statement(conn: pyodbc.Connection, table: str, listed: str) -> str:
	"""The statement that creates ``table`` from its column lines, one tab-indented each."""
	return f"CREATE TABLE {table} (\n\t{listed}\n)"


def drop_table_statement(conn: pyodbc.Connection, table: str) -> str:
	"""The statement that drops ``table`` itself, with no CASCADE."""
	return f"DROP TABLE {table}"


def delete_rows_statement(conn: pyodbc.Connection, table: str) -> str:
	"""The statement that removes every row of ``table``."""
	return f"DELETE FROM {table}"


def open_statement(conn: pyodbc.Connection, relation: str, columns: list[str]) -> str:
	"""The statement that opens a relation: on every column, or on those named, one a line."""
	if not columns:
		return f"SELECT * FROM {relation};"
	listed = ",\n    ".join(columns)
	return f"SELECT\n    {listed}\nFROM {relation};"


def replace_table_plan(
	conn: pyodbc.Connection, *, table: str, source: str, name: str, retired: str,
	local_source: str, staging_catalog: str, new_name: str,
) -> tuple[str, list[str], list[str]]:
	"""The statements that put ``source`` in the place of ``table``, as SQL Server does it.

	The table is dropped and the staging table renamed; the rename takes the staging
	table's own name (``local_source``) and names the catalog's procedure when one is given.
	Its arguments are named, as every call of a procedure in a provider module is.
	"""
	procedure = (
		f"{quote_identifier(staging_catalog)}.sys.sp_rename" if staging_catalog
		else "sp_rename")
	local = local_source.replace("'", "''")
	renamed = new_name.replace("'", "''")
	rename = f"EXEC {procedure} @objname = N'{local}', @newname = N'{renamed}'"
	return "committed", [f"DROP TABLE {table}", rename], []


def view_native_definition(conn: pyodbc.Connection, schema: str, view: str) -> str:
	"""The view's CREATE VIEW as SQL Server stores it (OBJECT_DEFINITION).

	A metadata primitive (backlog 698): retrieved by name, never composed here.
	Empty when there is none.
	"""
	rows = fetch_rows(
		conn,
		"SELECT OBJECT_DEFINITION(OBJECT_ID(:qualified)) AS definition",
		{"qualified": f"{quote_identifier(schema)}.{quote_identifier(view)}"},
	)
	definition = rows[0]["definition"] if rows else None
	return str(definition) if definition else ""


def column_states_null(conn: pyodbc.Connection) -> bool:
	"""Whether a nullable column's definition says NULL: SQL Server's does."""
	return True


def view_definition(conn: pyodbc.Connection, schema: str, view: str) -> str:
	"""One view's own DDL: the whole statement SQL Server stores, ended as its script is.

	Empty where the server holds no definition, so that no batch end is written alone.
	"""
	definition = view_native_definition(conn, schema, view)
	return definition.rstrip() + "\nGO" if definition else ""


def table_definition(
	conn: pyodbc.Connection, schema: str, table: str, column_definitions: list[str],
) -> str:
	"""One table's creation composed from its columns' definitions, as SQL Server writes it."""
	qualified = f"{quote_identifier(schema)}.{quote_identifier(table)}"
	listed = ",\n".join("    " + one for one in column_definitions)
	return f"CREATE TABLE {qualified} (\n{listed}\n);\nGO"


def replace_rows_plan(
	conn: pyodbc.Connection, table: str, source: str, listed: str,
) -> tuple[str, list[str], list[str]]:
	"""The statements that replace ``table``'s rows with ``source``'s, as SQL Server does it.

	``table`` and ``source`` are quoted references and ``listed`` the quoted column list.
	Returns ``(mode, statements, undo)``. The connection is transactional, so the removal and
	the copy are run in turn and committed together, or rolled back together by the
	connection: there is no statement to undo with.
	"""
	removal = delete_rows_statement(conn, table)
	copy = f"INSERT INTO {table} ({listed}) SELECT {listed} FROM {source}"
	return "committed", [removal, copy], []


# Each routine kind's listing: the sys.objects types it answers for, fixed.
_ROUTINE_LISTINGS: dict[str, str] = {
	kind: (
		"SELECT s.name AS schema_name, o.name AS routine_name, o.type AS object_type "
		"FROM sys.objects o "
		"JOIN sys.schemas s ON s.schema_id = o.schema_id "
		f"WHERE o.type IN ({object_types}) AND o.is_ms_shipped = 0 "
		"AND (:schema IS NULL OR s.name = :schema) "
		"ORDER BY s.name, o.name"
	)
	for kind, object_types in (
		("procedure", "'P'"),
		("function", "'FN', 'IF', 'TF'"),
	)
}

#: Each listed routine's parameters (backlog 747), over the same T-SQL object
#: types as its listing; no CLR type is listed. parameter_id 0 is a function's
#: return value, not a parameter.
_ROUTINE_PARAMETERS: dict[str, str] = {
	"procedure": (
		"SELECT s.name AS schema_name, o.name AS routine_name, p.parameter_id AS ordinal, "
		"p.name AS parameter_name, TYPE_NAME(p.user_type_id) AS data_type, "
		"p.is_output AS is_output "
		"FROM sys.parameters p "
		"JOIN sys.objects o ON o.object_id = p.object_id "
		"JOIN sys.schemas s ON s.schema_id = o.schema_id "
		"WHERE o.type IN ('P') AND o.is_ms_shipped = 0 AND p.parameter_id > 0 "
		"AND (:schema IS NULL OR s.name = :schema) "
		"ORDER BY s.name, o.name, p.parameter_id"
	),
	"function": (
		"SELECT s.name AS schema_name, o.name AS routine_name, p.parameter_id AS ordinal, "
		"p.name AS parameter_name, TYPE_NAME(p.user_type_id) AS data_type, "
		"p.is_output AS is_output "
		"FROM sys.parameters p "
		"JOIN sys.objects o ON o.object_id = p.object_id "
		"JOIN sys.schemas s ON s.schema_id = o.schema_id "
		"WHERE o.type IN ('FN', 'IF', 'TF') AND o.is_ms_shipped = 0 AND p.parameter_id > 0 "
		"AND (:schema IS NULL OR s.name = :schema) "
		"ORDER BY s.name, o.name, p.parameter_id"
	),
}


def _returns_rows(object_type: Any) -> bool | None:
	"""Whether a routine of this sys.objects type answers rows; None when unstated."""
	stated = str(object_type or "").strip()
	return (stated in ("IF", "TF")) if stated else None


def list_routines(
	conn: pyodbc.Connection,
	catalog: str,
	schema: str | None,
	kind: str,
) -> list[dict[str, Any]]:
	"""Return one routine kind from the connected database's catalog (backlog 726).

	SQL Server does not overload a routine name, so a name is unique within its
	schema and the returned signature is always empty -- the same reason
	``get_routine_definition`` takes no part of the signature in finding one.
	The connection is to ``catalog`` already; it is not otherwise used.

	Raises:
		DatabaseError: When ``kind`` is not a routine kind.
	"""
	statement = _ROUTINE_LISTINGS.get(kind)
	if statement is None:
		raise DatabaseError(f"sqlserver_utils: unsupported routine kind '{kind}'.")

	rows = fetch_rows(conn, statement, {"schema": schema or None})
	# The parameters (backlog 747). A T-SQL OUTPUT parameter is also passed in,
	# so it is INOUT. SQL Server keeps has_default_value and default_value only
	# for CLR routines, and none is listed, so whether a default exists is
	# unknown (None) rather than false, and no expression is exposed.
	parameters: dict[tuple[str, str], list[dict[str, Any]]] = {}
	for row in fetch_rows(conn, _ROUTINE_PARAMETERS[kind], {"schema": schema or None}):
		routine = (str(row["schema_name"]), str(row["routine_name"]))
		parameters.setdefault(routine, []).append({
			"name": str(row["parameter_name"] or ""),
			"ordinal": int(row["ordinal"]),
			"type": str(row["data_type"] or ""),
			"mode": "INOUT" if row["is_output"] else "IN",
			"has_default": None,
			"default": None,
		})
	return [
		{
			"schema": str(row["schema_name"]),
			"name": str(row["routine_name"]),
			"signature": "",
			"parameters": parameters.get(
				(str(row["schema_name"]), str(row["routine_name"])), [],
			),
			# Inline (IF) and multi-statement (TF) table-valued functions answer
			# rows; a scalar function (FN) one value; an unstated type is
			# unknown, not "one value" (backlog 822).
			"returns_rows": _returns_rows(row.get("object_type")),
		}
		for row in rows
	]


def get_routine_definition(
	conn: pyodbc.Connection,
	catalog: str,
	schema: str,
	name: str,
	signature: str,
	kind: str,
) -> str:
	"""One routine's definition as SQL Server itself stores it.

	A metadata primitive: the server's own source, retrieved by name through
	``OBJECT_DEFINITION`` -- never composed here. SQL Server does not overload
	a routine name, so the signature takes no part in finding one.

	Raises:
		DatabaseError: When there is no such routine.
	"""
	qualified = f"{quote_identifier(schema)}.{quote_identifier(name)}"
	rows = fetch_rows(
		conn,
		"SELECT OBJECT_DEFINITION(OBJECT_ID(:qualified)) AS definition",
		{"qualified": qualified},
	)
	definition = rows[0]["definition"] if rows else None
	if not definition:
		raise DatabaseError(f"sqlserver_utils: {kind} not found: {schema}.{name}")
	return str(definition)


def user_type_catalog(conn: pyodbc.Connection, schema: str, name: str) -> dict[str, Any]:
	"""One user-defined type as SQL Server's catalog states it.

	A metadata primitive: what the server says, not DDL. An alias type's base
	is spelled the way SQL Server declares it, parameters included. A table or
	CLR type is reported by that kind. Empty when there is no such type.

	Returns:
		``{"kind", "base_type", "default", "not_null", "labels"}``.
	"""
	rows = fetch_rows(
		conn,
		"SELECT base.name AS base_name, t.max_length AS max_length, t.precision AS precision, "
		"t.scale AS scale, t.is_table_type AS is_table_type, t.is_assembly_type AS is_assembly_type "
		"FROM sys.types t "
		"JOIN sys.schemas s ON s.schema_id = t.schema_id "
		"LEFT JOIN sys.types base ON base.user_type_id = t.system_type_id "
		"WHERE s.name = :schema AND t.name = :name AND t.is_user_defined = 1",
		{"schema": schema, "name": name},
	)
	if not rows:
		return {}
	row = rows[0]
	if row["is_table_type"]:
		kind, base_type = "table", ""
	elif row["is_assembly_type"]:
		kind, base_type = "clr", ""
	else:
		kind = "alias"
		base_type = _sqlserver_column_type(
			row["base_name"], row["max_length"], row["precision"], row["scale"],
		)
	return {"kind": kind, "base_type": base_type, "default": None, "not_null": False, "labels": []}


def sequence_catalog(conn: pyodbc.Connection, schema: str, name: str) -> dict[str, Any]:
	"""One sequence as SQL Server's catalog states it.

	A metadata primitive: what the server says, not DDL. Empty when there is
	no such sequence.

	Returns:
		``{"start", "increment", "minimum", "maximum", "cycle"}``.
	"""
	rows = fetch_rows(
		conn,
		"SELECT seq.start_value AS start_value, seq.increment AS increment, "
		"seq.minimum_value AS minimum_value, seq.maximum_value AS maximum_value, "
		"seq.is_cycling AS is_cycling "
		"FROM sys.sequences seq JOIN sys.schemas s ON s.schema_id = seq.schema_id "
		"WHERE s.name = :schema AND seq.name = :name",
		{"schema": schema, "name": name},
	)
	if not rows:
		return {}
	row = rows[0]
	return {
		"start": row["start_value"], "increment": row["increment"],
		"minimum": row["minimum_value"], "maximum": row["maximum_value"],
		"cycle": bool(row["is_cycling"]),
	}


def sequence_definition(conn: pyodbc.Connection, schema: str, name: str) -> str:
	"""One sequence's definition, composed from what SQL Server's catalog states of it.

	A script ends each statement's batch. Empty when the catalog holds no such sequence.
	"""
	catalog = sequence_catalog(conn, schema, name)
	if not catalog:
		return ""
	qualified = f"{quote_identifier(schema)}.{quote_identifier(name)}"
	return (
		f"CREATE SEQUENCE {qualified} START WITH {catalog['start']} "
		f"INCREMENT BY {catalog['increment']} "
		f"MINVALUE {catalog['minimum']} MAXVALUE {catalog['maximum']} "
		f"{'CYCLE' if catalog['cycle'] else 'NO CYCLE'};\nGO"
	)


def user_type_definition(
	conn: pyodbc.Connection, schema: str, name: str, catalog: dict[str, Any],
) -> str:
	"""One alias type's definition, composed from what ``user_type_catalog`` states.

	A script ends each statement's batch.

	Raises:
		DatabaseError: When the type is of a kind SQL Server's types are not stated as here.
	"""
	qualified = f"{quote_identifier(schema)}.{quote_identifier(name)}"
	kind = str(catalog["kind"])
	if kind == "alias":
		return f"CREATE TYPE {qualified} FROM {catalog['base_type']};\nGO"
	raise DatabaseError(f"type {schema}.{name} is a {kind}, which is not stated for SQL Server")


def constraint_definition(
	conn: pyodbc.Connection, schema: str, table: str, name: str, catalog: dict[str, Any],
) -> str:
	"""One key's or constraint's standalone definition, composed from SQL Server's catalog.

	Added to its table afterwards; a script ends each statement's batch. ``catalog`` is what
	``constraint_catalog`` stated of it.

	Raises:
		DatabaseError: When the constraint is of a kind that has no standalone form here.
	"""
	def listed(names: Any) -> str:
		return ", ".join(quote_identifier(column) for column in names)

	kind = str(catalog["kind"])
	if kind == "primary_key":
		clause = f"PRIMARY KEY ({listed(catalog['columns'])})"
	elif kind == "unique":
		clause = f"UNIQUE ({listed(catalog['columns'])})"
	elif kind == "foreign_key":
		clause = (
			f"FOREIGN KEY ({listed(catalog['columns'])}) REFERENCES "
			f"{quote_identifier(catalog['referenced_schema'])}."
			f"{quote_identifier(catalog['referenced_table'])} "
			f"({listed(catalog['referenced_columns'])})"
		)
	elif kind == "check" and catalog.get("check"):
		clause = f"CHECK ({catalog['check']})"
	else:
		raise DatabaseError(
			f"constraint {schema}.{table}.{name}: no standalone sqlserver form for a {kind}")
	head = (
		f"ALTER TABLE {quote_identifier(schema)}.{quote_identifier(table)} "
		f"ADD CONSTRAINT {quote_identifier(name)}"
	)
	return f"{head} {clause};\nGO"


def trigger_native_definition(
	conn: pyodbc.Connection, schema: str, table: str, name: str,
) -> str:
	"""One trigger's CREATE TRIGGER statement as SQL Server itself stores it.

	A metadata primitive: ``OBJECT_DEFINITION``, retrieved by the trigger's
	table and name -- never by a handle a caller carries, and never composed
	here. Empty when the table has no such trigger.
	"""
	rows = fetch_rows(
		conn,
		"SELECT OBJECT_DEFINITION(tr.object_id) AS definition FROM sys.triggers tr "
		"JOIN sys.objects p ON p.object_id = tr.parent_id "
		"JOIN sys.schemas s ON s.schema_id = p.schema_id "
		"WHERE s.name = :schema AND p.name = :table AND tr.name = :name",
		{"schema": schema, "table": table, "name": name},
	)
	return str((rows[0] if rows else {}).get("definition") or "")


# SQL Server's constraint object types, in Rey's words.
_CONSTRAINT_KIND: dict[str, str] = {
	"PK": "primary_key", "F": "foreign_key", "UQ": "unique", "C": "check", "D": "default",
}


def constraint_catalog(
	conn: pyodbc.Connection, schema: str, table: str, name: str,
	*, database_name: str = "",
) -> dict[str, Any]:
	"""One constraint on one table as SQL Server's catalog states it.

	A ``database_name`` names the database whose catalog is read -- the one a
	table in another database on this server sits in (backlog 727); empty
	reads the connected database.

	A metadata primitive: what the server says, not DDL. Columns and the
	columns they reference in key order. Empty when the table has no such
	constraint.

	Returns:
		``{"kind", "columns", "referenced_schema", "referenced_table",
		"referenced_columns", "check"}``.
	"""
	db = _database_prefix(database_name)
	found = fetch_rows(
		conn,
		f"SELECT o.object_id AS object_id, o.type AS type FROM {db}sys.objects o "
		f"JOIN {db}sys.tables t ON t.object_id = o.parent_object_id "
		f"JOIN {db}sys.schemas s ON s.schema_id = t.schema_id "
		"WHERE s.name = :schema AND t.name = :table AND o.name = :name",
		{"schema": schema, "table": table, "name": name},
	)
	if not found:
		return {}
	object_id = found[0]["object_id"]
	kind = _CONSTRAINT_KIND.get(str(found[0]["type"]).strip(), str(found[0]["type"]).strip())
	catalog: dict[str, Any] = {
		"kind": kind, "columns": [], "referenced_schema": "", "referenced_table": "",
		"referenced_columns": [], "check": None,
	}
	if kind in ("primary_key", "unique"):
		catalog["columns"] = [str(row["column_name"]) for row in fetch_rows(
			conn,
			f"SELECT c.name AS column_name FROM {db}sys.key_constraints k "
			f"JOIN {db}sys.index_columns ic ON ic.object_id = k.parent_object_id "
			"AND ic.index_id = k.unique_index_id "
			f"JOIN {db}sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
			"WHERE k.object_id = :object_id ORDER BY ic.key_ordinal",
			{"object_id": object_id},
		)]
	elif kind == "foreign_key":
		keys = fetch_rows(
			conn,
			"SELECT pc.name AS column_name, rs.name AS referenced_schema, "
			"rt.name AS referenced_table, rc.name AS referenced_column "
			f"FROM {db}sys.foreign_key_columns fkc "
			f"JOIN {db}sys.columns pc ON pc.object_id = fkc.parent_object_id "
			"AND pc.column_id = fkc.parent_column_id "
			f"JOIN {db}sys.tables rt ON rt.object_id = fkc.referenced_object_id "
			f"JOIN {db}sys.schemas rs ON rs.schema_id = rt.schema_id "
			f"JOIN {db}sys.columns rc ON rc.object_id = fkc.referenced_object_id "
			"AND rc.column_id = fkc.referenced_column_id "
			"WHERE fkc.constraint_object_id = :object_id ORDER BY fkc.constraint_column_id",
			{"object_id": object_id},
		)
		if keys:
			catalog["columns"] = [str(row["column_name"]) for row in keys]
			catalog["referenced_schema"] = str(keys[0]["referenced_schema"])
			catalog["referenced_table"] = str(keys[0]["referenced_table"])
			catalog["referenced_columns"] = [str(row["referenced_column"]) for row in keys]
	elif kind == "check":
		clauses = fetch_rows(
			conn,
			f"SELECT definition AS check_clause FROM {db}sys.check_constraints "
			"WHERE object_id = :object_id",
			{"object_id": object_id},
		)
		catalog["check"] = clauses[0]["check_clause"] if clauses else None
	return catalog


def index_column_catalog(
	conn: pyodbc.Connection, schema: str, table: str, index: str,
	*, database_name: str = "",
) -> dict[str, Any]:
	"""One index on one table as SQL Server's catalog states it.

	A ``database_name`` names the database whose catalog is read -- the one a
	table in another database on this server sits in (backlog 727); empty
	reads the connected database.

	A metadata primitive: what the server says, not DDL. Columns in key order.
	Empty when the table has no such index.

	Returns:
		``{"unique", "primary", "columns"}``.
	"""
	db = _database_prefix(database_name)
	rows = fetch_rows(
		conn,
		"SELECT i.is_unique AS is_unique, i.is_primary_key AS is_primary, c.name AS column_name "
		f"FROM {db}sys.indexes i "
		f"JOIN {db}sys.tables t ON t.object_id = i.object_id "
		f"JOIN {db}sys.schemas s ON s.schema_id = t.schema_id "
		f"JOIN {db}sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
		f"JOIN {db}sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
		"WHERE s.name = :schema AND t.name = :table AND i.name = :index "
		"ORDER BY ic.key_ordinal",
		{"schema": schema, "table": table, "index": index},
	)
	if not rows:
		return {}
	return {
		"unique": bool(rows[0]["is_unique"]),
		"primary": bool(rows[0]["is_primary"]),
		"columns": [str(row["column_name"]) for row in rows],
	}


def index_definition(
	conn: Any, schema: str, table: str, index: str, catalog: dict[str, Any],
) -> str:
	"""One index's definition, composed from the key columns SQL Server's catalog states.

	``catalog`` is what ``index_column_catalog`` stated of it: whether it is unique and its
	key columns in order. SQL Server supplies no statement of its own for one, and a script
	ends each statement's batch.
	"""
	columns = ", ".join(quote_identifier(column) for column in catalog["columns"])
	unique = "UNIQUE " if catalog["unique"] else ""
	return (
		f"CREATE {unique}INDEX {quote_identifier(index)} "
		f"ON {quote_identifier(schema)}.{quote_identifier(table)} ({columns});\nGO"
	)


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
        SQL text ready for parameterized execution.

    Raises
    ------
    RuntimeError
        If init_db() has not been called yet.
    KeyError
        If no SQL file with that stem was found in sql_dir.
    """
    _require_init()
    if name not in _SQL:
        raise ConfigError(
            f"SQL query '{name}' not found. "
            f"Available: {sorted(_SQL.keys())}"
        )
    return _SQL[name]


def is_truncation_error(exc: Exception) -> bool:
    """
    Return True if ``exc`` is the SQL Server truncation error (8152).

    Used by DBAdapter to surface a backend-neutral signal that a failing
    bulk insert is recoverable by widening one or more columns. The
    actual remediation (which proc / SQL to run) is driven by the app
    via a configured sql_config — this function only classifies the
    exception.
    """
    return _is_truncation_error(exc, _TRUNCATION_ERROR)


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _require_init() -> None:
    """Raise RuntimeError if init_db() has not been called."""
    if _sql_dir is None:
        raise StateError(
            "sqlserver_utils.init_db() must be called before using the database."
        )


def _run_cursor(
    conn: pyodbc.Connection,
    sql: str,
    params: Optional[list[Any]],
    error_context: str,
) -> pyodbc.Cursor:
    """
    Open a cursor, execute SQL with params, and return the open cursor.

    Wraps pyodbc.Error into DatabaseError using error_context as the
    message prefix. Used by execute().

    Parameters
    ----------
    conn : pyodbc.Connection
        Open pyodbc connection.
    sql : str
        SQL string to execute — already loaded or built by the caller.
    params : Optional[list[Any]]
        Positional parameters. None is treated as empty list.
    error_context : str
        Human-readable prefix for the DatabaseError message
        (e.g. "Query 'get_users'" or "Stored procedure 'dbo.pIns_Batch'").

    Returns
    -------
    pyodbc.Cursor
        Executed cursor. Caller must close it when done.

    Raises
    ------
    DatabaseError
        If execution fails.
    """
    cursor = conn.cursor()
    try:
        cursor.execute(sql, params or [])
        _logger.debug("_run_cursor: %s", error_context)
        return cursor
    except pyodbc.Error as exc:
        cursor.close()
        raise DatabaseError(f"{error_context} failed: {_reason(exc)}") from None


def _cursor_to_dicts(cursor: pyodbc.Cursor) -> list[dict[str, Any]]:
    """
    Convert all rows from an open cursor to a list of column-keyed dicts.

    Column names are taken from cursor.description. The cursor is not
    closed by this function — the caller is responsible for closing it.

    Parameters
    ----------
    cursor : pyodbc.Cursor
        An executed cursor with results available.

    Returns
    -------
    list[dict[str, Any]]
        All result rows as dicts. Empty list if no rows matched.

    Raises
    ------
    DatabaseError
        If fetching results fails.
    """
    try:
        columns = [col[0] for col in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
    except pyodbc.Error as exc:
        raise DatabaseError(f"Failed to fetch cursor results: {_reason(exc)}") from None



def _build_connection_string(db_cfg: Any, *, ctx: Any = None) -> str:
    """
    Build a pyodbc connection string from a db_cfg Namespace.

    Authentication is driven by the authentication.type key in the
    connection config — never inferred from the absence of a user field.

    Supported authentication types:
        trusted_connection  — Windows Authentication (Trusted_Connection=yes)
        sql_server          — SQL Server Authentication (UID/PWD from the
                              environment, read as the string is built)

    Parameters
    ----------
    db_cfg : Any
        Single connection Namespace from the configured connections.
    ctx : Any
        Application context, for the env declarations a credential reference
        may name; resolution is the shared SecretResolver's (#1532).

    Returns
    -------
    str
        Fully-formed pyodbc connection string. Holds the credential, so it
        goes straight to the driver and is never logged or stored.

    Raises
    ------
    ConfigError
        If authentication.type is missing or not a recognised value, or a
        credential names an environment variable that cannot be read now.
    """
    host      = str(db_cfg.host)
    port      = int(getattr(db_cfg, "port", 1433))
    db        = str(db_cfg.database)
    driver    = str(getattr(db_cfg, "driver", "ODBC Driver 17 for SQL Server"))
    auth      = getattr(db_cfg, "authentication", None)
    auth_type = str(getattr(auth, "type", "")).strip().lower()

    # Include port in server string only when non-default.
    server = f"{host},{port}" if port != 1433 else host

    base = (
        f"Driver={{{driver}}};"
        f"Server={server};"
        f"Database={db};"
    )

    if auth_type == "trusted_connection":
        return base + "Trusted_Connection=yes;"

    if auth_type == "sql_server":
        # Resolved here, into the string that opens the connection and nowhere
        # else (#1532). The user may be an ordinary value or a reference; the
        # password is a secret field -- empty means none, anything else is a
        # secret reference.
        name     = getattr(db_cfg, "name", "?")
        secrets  = SecretResolver.for_context(ctx)
        user     = str(secrets.resolve_literal_or_reference(
            getattr(db_cfg, "user", "") or "", owner=f"connection '{name}' user")).strip()
        password = (secrets.resolve_optional(
            getattr(db_cfg, "password", None), owner=f"connection '{name}' password")
            or "").strip()
        return base + f"UID={user};PWD={password};"

    raise ConfigError(
        f"Connection '{getattr(db_cfg, 'name', '?')}' has missing or unrecognised "
        f"authentication.type '{auth_type}'. "
        f"Must be 'trusted_connection' or 'sql_server'."
    )

def _connect_with_retry(conn_str: str, timeout: int) -> pyodbc.Connection:
    """
    Open a pyodbc connection with exponential backoff on failure.

    Parameters
    ----------
    conn_str : str
        Fully-formed pyodbc connection string.
    timeout : int
        Login timeout in seconds passed to pyodbc.connect().

    Returns
    -------
    pyodbc.Connection
        Open connection with autocommit=False.

    Raises
    ------
    DatabaseError
        If all _MAX_CONNECT_ATTEMPTS attempts fail.
    """
    last_exc: Exception | None = None

    for attempt in range(1, _MAX_CONNECT_ATTEMPTS + 1):
        try:
            conn = pyodbc.connect(conn_str, timeout=timeout, autocommit=False)
            _logger.debug(
                "SQL Server connected (attempt %d of %d).",
                attempt,
                _MAX_CONNECT_ATTEMPTS,
            )
            return conn
        except pyodbc.Error as exc:
            last_exc = exc
            if attempt < _MAX_CONNECT_ATTEMPTS:
                delay = _CONNECT_BACKOFF_BASE * (2 ** (attempt - 1))
                _logger.warning(
                    "Connection attempt %d/%d failed — retrying in %.1fs: %s",
                    attempt, _MAX_CONNECT_ATTEMPTS, delay, exc,
                )
                time.sleep(delay)

    raise DatabaseError(
        f"SQL Server connection failed after {_MAX_CONNECT_ATTEMPTS} attempts."
    ) from last_exc


def _is_truncation_error(exc: Exception, error_code: int) -> bool:
    """
    Return True if exc is a pyodbc error with the given SQL Server error code.

    Checks error args first, falls back to string match for drivers
    that format error codes differently.

    Parameters
    ----------
    exc : Exception
        Exception to inspect.
    error_code : int
        SQL Server error code to match (e.g. 8152 for truncation).

    Returns
    -------
    bool
        True if the error code matches.
    """
    if not isinstance(exc, pyodbc.Error):
        return False
    args = getattr(exc, "args", ())
    if len(args) >= 2:
        try:
            return int(args[1]) == error_code
        except (ValueError, TypeError):
            pass
    return str(error_code) in str(exc)


def _normalize_db_nulls(value: Any) -> Any:
	if value == "":
		return None

	return value


def _prepare_bulk_insert_rows(
	rows: list[dict[str, Any]],
	columns: list[str],
) -> list[list[Any]]:
	return [
		[
			_normalize_db_nulls(row.get(col))
			for col in columns
		]
		for row in rows
	]

def _validate_identifier(name: str, label: str) -> None:
    """
    Validate a SQL identifier before interpolating into DDL.

    Only allows alphanumeric characters, underscores, dots (for
    schema.table references), and square brackets. Raises DatabaseError
    on any character that could be used for SQL injection.

    Parameters
    ----------
    name : str
        Identifier to validate.
    label : str
        Human-readable label used in error messages.

    Raises
    ------
    DatabaseError
        If the identifier contains disallowed characters.
    """
    if not re.fullmatch(r"[\w\.\[\]]+", name):
        raise DatabaseError(
            f"Invalid SQL identifier for {label}: '{name}'. "
            f"Only alphanumeric characters, underscores, dots, "
            f"and square brackets are permitted."
        )


def get_current_database(conn: pyodbc.Connection) -> str:
    """Return the active SQL Server database name."""
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT DB_NAME()")
        row = cursor.fetchone()
        return str(row[0]) if row and row[0] else ""
    finally:
        cursor.close()


def object_capabilities(conn: Any) -> dict[str, frozenset[str]]:
    """What SQL Server does with each kind of object: the one statement of it (#3040).

    ``inventory`` is the kinds its inventory emits, in the canonical vocabulary: a kind that is
    not there is one it does not list, and is unsupported where it would otherwise read as an
    object that is not there. ``definition`` is the kinds a definition is given for, and
    ``create`` and ``drop`` the kinds a database object creates and drops by its statement.
    A provider's own statement, not the object model's: coverage is not widened by it.
    """
    listed = frozenset({
        "schemas", "tables", "views", "procedures", "functions", "triggers", "sequences",
        "constraints", "primary_keys", "foreign_keys", "indexes", "types",
    })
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


def list_database_objects(
    conn: pyodbc.Connection,
    database: str | None = None,
    kinds: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Return exportable SQL Server objects with discoverable dependencies.

    ``kinds`` is the filter the adapter passes for a targeted lookup (#3040); this provider
    answers every kind, and each database object type claims its own entries.
    """
    del database, kinds
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            WITH objs AS (
                SELECT 'schema' AS object_type, s.name AS schema_name, s.name AS object_name, NULL AS object_id
                FROM sys.schemas s
                WHERE s.name NOT IN ('sys', 'INFORMATION_SCHEMA')

                UNION ALL

                SELECT
                    CASE o.type
                        WHEN 'U' THEN 'table'
                        WHEN 'V' THEN 'view'
                        WHEN 'P' THEN 'procedure'
                        WHEN 'FN' THEN 'function'
                        WHEN 'TF' THEN 'function'
                        WHEN 'IF' THEN 'function'
                        WHEN 'TR' THEN 'trigger'
                        WHEN 'SO' THEN 'sequence'
                        WHEN 'PK' THEN 'constraint'
                        WHEN 'UQ' THEN 'constraint'
                        WHEN 'F' THEN 'constraint'
                        WHEN 'C' THEN 'constraint'
                        ELSE NULL
                    END AS object_type,
                    s.name AS schema_name,
                    o.name AS object_name,
                    o.object_id,
                    -- A constraint or trigger names its table; a constraint its
                    -- Rey kind (backlog 695).
                    CASE WHEN o.type IN ('PK', 'UQ', 'F', 'C', 'TR')
                        THEN OBJECT_NAME(o.parent_object_id) END AS table_name,
                    CASE o.type
                        WHEN 'PK' THEN 'primary_key'
                        WHEN 'UQ' THEN 'unique'
                        WHEN 'F' THEN 'foreign_key'
                        WHEN 'C' THEN 'check'
                    END AS constraint_kind
                FROM sys.objects o
                JOIN sys.schemas s ON s.schema_id = o.schema_id
                WHERE s.name NOT IN ('sys', 'INFORMATION_SCHEMA')
                    -- 'D', a column default, is part of its table's DDL and not
                    -- exported as an object of its own (backlog 695).
                    AND o.type IN ('U', 'V', 'P', 'FN', 'TF', 'IF', 'TR', 'SO', 'PK', 'UQ', 'F', 'C')

                UNION ALL

                SELECT 'index', s.name, i.name, i.object_id, t.name, NULL
                FROM sys.indexes i
                JOIN sys.tables t ON t.object_id = i.object_id
                JOIN sys.schemas s ON s.schema_id = t.schema_id
                WHERE i.name IS NOT NULL
                    AND i.type > 0
                    -- A primary key's or unique constraint's backing index is
                    -- that constraint, listed as such; not an index of its own
                    -- (backlog 695).
                    AND i.is_primary_key = 0
                    AND i.is_unique_constraint = 0
                    AND s.name NOT IN ('sys', 'INFORMATION_SCHEMA')

                UNION ALL

                SELECT 'type', s.name, t.name, NULL, NULL, NULL
                FROM sys.types t
                JOIN sys.schemas s ON s.schema_id = t.schema_id
                WHERE t.is_user_defined = 1
                    -- Alias types only: a table or CLR type is not a kind
                    -- DatabaseUserDefinedType represents (backlog 695).
                    AND t.is_table_type = 0
                    AND t.is_assembly_type = 0
                    AND s.name NOT IN ('sys', 'INFORMATION_SCHEMA')
            )
            SELECT object_type, schema_name, object_name, object_id, table_name, constraint_kind
            FROM objs
            WHERE object_type IS NOT NULL
            ORDER BY object_type, schema_name, object_name
            """
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    db_name = get_current_database(conn)
    objects: list[dict[str, Any]] = []
    for row in rows:
        object_type = str(row[0])
        schema_name = str(row[1])
        object_name = str(row[2])
        object_id = int(row[3]) if row[3] is not None else None
        table = str(row[4]) if row[4] is not None else None
        kind = str(row[5]) if row[5] is not None else None
        objects.append(
            {
                "database": db_name,
                "object_type": object_type,
                "schema": schema_name,
                "name": object_name,
                "object_id": object_id,
                **({"table": table} if table is not None else {}),
                **({"kind": kind} if kind is not None else {}),
                "dependencies": _stated_dependencies(object_type, schema_name, table, kind),
            }
        )
    return objects


def _stated_dependencies(
    object_type: str, schema: str, table: str | None, kind: str | None,
) -> list[dict[str, str]] | None:
    """What the definition of an object makes certain it depends on, or None (#3040).

    ``sys.sql_expression_dependencies`` records neither what dynamic SQL names nor a reference
    it cannot resolve, and it holds no table's keys or foreign key's target; it was read for a
    key it could never find and stated ``[]`` where it had no row. So only what the object's own
    definition makes certain is stated: a schema and an alias type (built on a system type) name
    no object, and an index, a primary key and a unique constraint are defined on their table.
    Every other kind is not available, which is not ``[]``.
    """
    if object_type in ("schema", "type"):
        return []
    if table is not None and (object_type == "index" or kind in ("primary_key", "unique")):
        return [{"object_type": "table", "schema": schema, "name": table}]
    return None


def _sqlserver_column_type(type_name: str, max_len: int, precision: int, scale: int) -> str:
    """Return SQL Server type declaration with parameters when applicable."""
    t = str(type_name).lower()
    if t in {"nvarchar", "varchar", "nchar", "char", "varbinary", "binary"}:
        if max_len == -1:
            return f"{type_name}(MAX)"
        if t.startswith("n") and max_len and max_len > 0:
            return f"{type_name}({int(max_len // 2)})"
        return f"{type_name}({int(max_len)})"
    if t in {"decimal", "numeric"}:
        return f"{type_name}({int(precision)},{int(scale)})"
    if t in {"datetime2", "time", "datetimeoffset"}:
        return f"{type_name}({int(scale)})"
    return str(type_name)


