"""
Generic MySQL connection and query execution layer.

Owns all MySQL connections, query execution, transaction handling,
and bulk loading. No raw mysql.connector calls are permitted outside
this module.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from mysql.connector import Error as MySQLError

from rey_lib.errors.error_utils import AppError, DatabaseError
from rey_lib.logs import AppLogger
from rey_lib.secrets import SecretResolver
from rey_lib.errors.error_utils import ConfigError, StateError, UnsupportedDatabaseCapabilityError

__all__ = [
	"init_db",
	"get_connection",
	"get_current_database",
	"list_database_objects",
	"bulk_insert",
	"insert",
	"update",
	"delete",
	"load_sql",
	"fetch_rows",
	"get_table_columns",
	"quote_identifier",
	"is_truncation_error",
]

_logger = AppLogger(__name__)


def _reason(exc: BaseException) -> str:
    """A driver failure as its class, error number and SQLSTATE (#1357).

    The server's message can quote the value that failed, so it is not kept.
    """
    if isinstance(exc, AppError):
        # Already rey_lib's own governed message, not the driver's.
        return str(exc)
    parts = [type(exc).__name__]
    errno = getattr(exc, "errno", None)
    if errno:
        parts.append(f"errno {errno}")
    state = getattr(exc, "sqlstate", None)
    if state:
        parts.append(f"SQLSTATE {state}")
    return "; ".join(parts)

_sql_dir: Path | None = None
_SQL: dict[str, str] = {}

_MAX_CONNECT_ATTEMPTS: int = 3
_CONNECT_BACKOFF_BASE: float = 1.0

_TRUNCATION_ERROR: int = 1406


def init_db(sql_dir: Path) -> None:
	global _sql_dir, _SQL

	sql_dir = Path(sql_dir).resolve()

	if not sql_dir.exists():
		raise FileNotFoundError(f"SQL directory not found: {sql_dir}")

	_sql_dir = sql_dir
	_SQL = {
		p.stem: p.read_text(encoding="utf-8")
		for p in sorted(sql_dir.glob("*.sql"))
	}

	_logger.debug(
		"mysql_utils initialised — sql_dir: %s (%d file(s) loaded)",
		sql_dir,
		len(_SQL),
	)


def get_connection(db_cfg: Any, *, ctx: Any = None) -> Any:
	timeout = int(getattr(db_cfg, "timeout", 30))
	return _connect_with_retry(db_cfg, timeout, ctx=ctx)


def bulk_insert(
	conn: Any,
	schema: str,
	table: str,
	rows: list[dict[str, Any]],
	columns: list[str],
) -> tuple[Any, Any, int]:
	"""Built here -- the statement, its parameter rows and their count as one batch --
	and executed natively by the table through ``DatabaseQuery.run`` (#1688).
	"""
	if not rows:
		_logger.debug("bulk_insert: no rows to insert into %s.%s", schema, table)
		return None, [], 0

	_validate_identifier(schema, "schema")
	_validate_identifier(table, "table")

	for col in columns:
		_validate_identifier(col, "column")

	value_rows = _prepare_bulk_insert_rows(rows, columns)

	try:
		from sqlalchemy import column, insert, table as sql_table

		statement = insert(
			sql_table(table, *(column(name) for name in columns), schema=schema)
		)
		parameter_rows = [
			{column_name: value for column_name, value in zip(columns, value_row)}
			for value_row in value_rows
		]
		return statement, parameter_rows, len(parameter_rows)
	except Exception as exc:
		raise DatabaseError(f"bulk_insert failed for {schema}.{table}: {_reason(exc)}") from None


def _bound_value(value: Any) -> Any:
	"""A value as this provider binds it: a mapping or list travels as JSON text."""
	if isinstance(value, (dict, list)):
		import json

		return json.dumps(value, default=str)
	return value


def _validated_target(schema: str, table: str, columns: list[str]) -> None:
	"""Refuse a schema, table or column name this provider will not address."""
	_validate_identifier(schema, "schema")
	_validate_identifier(table, "table")
	for name in columns:
		_validate_identifier(name, "column")


def insert(conn: Any, schema: str, table: str, row: dict[str, Any]) -> tuple[Any, Any]:
	"""Insert one row into a table with one primary-key column; that row's key value.

	Built here and executed by the table through ``DatabaseQuery.run``
	(#1687): the answer is the statement and its parameters.

	The primary key is read from the catalog through the SQLAlchemy inspector.
	MySQL returns no row from an insert, so the key value is the row's own when
	it supplies one, and otherwise the generated value the driver reports
	(``lastrowid``). Values are bound by SQLAlchemy. It does not commit.

	Raises:
		DatabaseError: If a name is not a plain identifier, the table has no
			single-column primary key, or the insert fails.
	"""
	from rey_lib.db._sqlalchemy import inspect_primary_key
	from sqlalchemy import column, insert as sql_insert, table as sql_table
	from sqlalchemy.exc import SQLAlchemyError

	_validated_target(schema, table, list(row))
	try:
		key_columns = inspect_primary_key(conn, schema, table)
	except SQLAlchemyError as exc:
		raise DatabaseError(
			f"insert: could not read the primary key of {schema}.{table}: {_reason(exc)}"
		) from None
	if len(key_columns) != 1:
		raise DatabaseError(
			f"insert: {schema}.{table} has {len(key_columns)} primary-key column(s); "
			"insert needs exactly one."
		)
	target = sql_table(table, *(column(name) for name in row), schema=schema)
	statement = sql_insert(target).values(
		{name: _bound_value(value) for name, value in row.items()}
	)
	return statement, {}


def update(
	conn: Any, schema: str, table: str, values: dict[str, Any], criteria: dict[str, Any],
) -> tuple[Any, Any]:
	"""Set ``values`` on the rows matching every ``criteria`` equality; the rows affected.

	Built here and executed by the table through ``DatabaseQuery.run``
	(#1687): the answer is the statement and its parameters.

	Values and criteria are bound by SQLAlchemy; a criterion of None matches
	NULL. It does not commit.

	Raises:
		DatabaseError: If a name is not a plain identifier or the update fails.
	"""
	from sqlalchemy import column, table as sql_table, update as sql_update

	_validated_target(schema, table, [*values, *criteria])
	target = sql_table(
		table, *(column(name) for name in dict.fromkeys([*values, *criteria])), schema=schema,
	)
	statement = (
		sql_update(target)
		.where(*(target.c[name] == value for name, value in criteria.items()))
		.values({name: _bound_value(value) for name, value in values.items()})
	)
	return statement, {}


def delete(conn: Any, schema: str, table: str, criteria: dict[str, Any]) -> tuple[Any, Any]:
	"""Remove the rows matching every ``criteria`` equality; the rows affected.

	Built here and executed by the table through ``DatabaseQuery.run``
	(#1687): the answer is the statement and its parameters.

	Criteria are bound by SQLAlchemy; a criterion of None matches NULL. It
	does not commit.

	Raises:
		DatabaseError: If a name is not a plain identifier or the delete fails.
	"""
	from sqlalchemy import column, delete as sql_delete, table as sql_table

	_validated_target(schema, table, list(criteria))
	target = sql_table(table, *(column(name) for name in criteria), schema=schema)
	statement = sql_delete(target).where(
		*(target.c[name] == value for name, value in criteria.items())
	)
	return statement, {}


def get_table_columns(conn: Any, schema: str, table: str) -> list[str]:
	from rey_lib.db._sqlalchemy import inspect_schema

	metadata = inspect_schema(conn, schema)
	table_metadata = next(
		(item for item in metadata["tables"] if item["name"] == table), None
	)
	if table_metadata is None:
		return []
	return [str(column["name"]) for column in table_metadata["columns"]]


def quote_identifier(value: str) -> str:
	return "`" + value.replace("`", "``") + "`"


def cancel_execution(conn: Any, driver: Any) -> None:
	"""Cancel only the pinned native query, through the canonical SQL path."""
	from rey_lib.db.database_query import DatabaseQuery

	identity = int(driver.connection_id)
	with conn.cancellation_connection() as control:
		DatabaseQuery(f"KILL QUERY {identity}").run(control)


def execute_statements(
	conn: Any,
	sql_text: str,
	*,
	params: dict[str, Any] | None = None,
	limit: int | None = 1_000,
	result_mode: str = "dataset_result",
	commit: bool = False,
	inserted_key: bool = False,
	batch_size: int | None = None,
) -> list[Any]:
	"""Run the text on the connection's SQLAlchemy session and return its result (#1686).

	Executed through the session (``exec_driver_sql``), so a statement begins
	the session's own transaction and the caller's ``commit`` and ``rollback``
	end it: the connection is not autocommit, and the transaction stays the
	caller's. Nothing is committed here.

	One result per execution: the session exposes the statement's result and
	its affected-row count. ``limit=None`` reads every row. Bound parameters,
	``scalar_result``, ``no_return`` and an execution-owned transaction
	(``commit``) are not executed here, as on the generic path MySQL used
	before, and are declined before anything runs.

	A statement this provider's builders produced (#1687) runs as it was built,
	its values bound in it. MySQL returns no row from an insert, so
	``inserted_key`` is answered as the insert has always answered it: the
	row's own key value where the statement supplies one, otherwise the
	generated value the driver reports (``lastrowid``).

	Raises:
		UnsupportedDatabaseCapabilityError: For params, scalar_result,
			no_return or commit; nothing was executed.
		DatabaseError: If the statement fails.
	"""
	from rey_lib.db._sqlalchemy import core_connection
	from rey_lib.db.database_query import DatabaseQuery, StatementResult
	from sqlalchemy.exc import SQLAlchemyError

	if batch_size is not None and not isinstance(sql_text, str) and not commit:
		# The bulk path's native batching (#1688): SQLAlchemy executemany on the
		# session, one execute per batch of parameter rows.
		try:
			session = core_connection(conn)
			rows = list(params or [])
			size = max(1, int(batch_size))
			for start in range(0, len(rows), size):
				operation = DatabaseQuery._current()
				if operation is not None:
					operation._check_cancelled()
				session.execute(sql_text, rows[start:start + size])
		except SQLAlchemyError as exc:
			driver_failure = getattr(exc, "orig", None) or exc
			raise DatabaseError(f"mysql_utils: execution failed: {_reason(driver_failure)}",
				cancelled=getattr(driver_failure, "errno", None) == 1317) from None
		return []
	if params or result_mode != "dataset_result" or commit or batch_size is not None:
		raise UnsupportedDatabaseCapabilityError(
			"mysql_utils: bound parameters, scalar_result, no_return and commit are not "
			"executed by execute_statements; nothing was executed."
		)
	session = core_connection(conn)
	try:
		result = (session.exec_driver_sql(sql_text) if isinstance(sql_text, str)
				  else session.execute(sql_text))
		try:
			if inserted_key and not isinstance(sql_text, str):
				return [_inserted_key(conn, sql_text, result)]
			columns = [str(name) for name in result.keys()] if result.returns_rows else []
			values = (result.fetchall() if limit is None
					  else result.fetchmany(max(1, int(limit)))) if columns else []
			count = int(result.rowcount)
		finally:
			result.close()
	except SQLAlchemyError as exc:
		# The driver's own failure beneath SQLAlchemy's wrapper, as the read path
		# has always reported it: its class, error number and SQLSTATE.
		driver_failure = getattr(exc, "orig", None) or exc
		raise DatabaseError(f"mysql_utils: execution failed: {_reason(driver_failure)}",
			cancelled=getattr(driver_failure, "errno", None) == 1317) from None
	return [StatementResult(
		columns=columns,
		rows=[dict(zip(columns, row)) for row in values],
		row_count=count if count >= 0 else None,
	)]


def _inserted_key(conn: Any, statement: Any, result: Any) -> Any:
	"""The inserted row's key, as this provider's insert has always answered it (#1687).

	The row's own value of the table's one primary-key column where the
	statement supplies one; otherwise the generated value the driver reports.
	"""
	from rey_lib.db._sqlalchemy import inspect_primary_key
	from rey_lib.db.database_query import StatementResult

	key = inspect_primary_key(conn, statement.table.schema, statement.table.name)[0]
	supplied = statement.compile().params.get(key)
	value = supplied if supplied is not None else result.lastrowid
	return StatementResult(columns=[key], rows=[{key: value}], row_count=int(result.rowcount))


def fetch_rows(conn: Any, sql_text: str, params: dict[str, Any]) -> list[dict[str, Any]]:
	"""Run one read query with named ``:name`` parameters and return its rows.

	A connector primitive: the statement is the caller's, and binding is this
	driver's -- SQLAlchemy binds ``:name`` itself. It does NOT commit.

	Raises:
		DatabaseError: If the query fails.
	"""
	from rey_lib.db._sqlalchemy import core_connection
	from sqlalchemy import text

	try:
		result = core_connection(conn).execute(text(sql_text), dict(params))
		return [dict(row) for row in result.mappings()]
	except Exception as exc:
		raise DatabaseError(f"fetch_rows failed: {_reason(exc)}") from None


def table_native_definition(conn: Any, schema: str, table: str) -> str:
	"""The CREATE TABLE statement MySQL itself reports for one table, as it reports it.

	A metadata primitive: the server's own definition, ENGINE and character set
	included -- retrieved, never composed here. Empty when there is none.
	"""
	rows = fetch_rows(
		conn, f"SHOW CREATE TABLE {quote_identifier(schema)}.{quote_identifier(table)}", {},
	)
	return str((rows[0] if rows else {}).get("Create Table") or "")


def constraint_definition(
	conn: Any, schema: str, table: str, name: str, catalog: dict[str, Any],
) -> str:
	"""One key's or constraint's standalone definition, composed from MySQL's catalog.

	Added to its table afterwards. ``catalog`` is what ``constraint_catalog`` stated of it.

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
			f"constraint {schema}.{table}.{name}: no standalone mysql form for a {kind}")
	head = (
		f"ALTER TABLE {quote_identifier(schema)}.{quote_identifier(table)} "
		f"ADD CONSTRAINT {quote_identifier(name)}"
	)
	return f"{head} {clause};"


def trigger_native_definition(conn: Any, schema: str, table: str, name: str) -> str:
	"""One trigger's CREATE TRIGGER statement as MySQL itself reports it.

	A metadata primitive: ``SHOW CREATE TRIGGER``, retrieved -- never composed
	here -- once the catalog confirms the trigger fires on ``table``. Empty
	when the table has no such trigger.
	"""
	found = fetch_rows(
		conn,
		"SELECT 1 AS present FROM information_schema.triggers "
		"WHERE trigger_schema = :schema AND event_object_table = :table AND trigger_name = :name",
		{"schema": schema, "table": table, "name": name},
	)
	if not found:
		return ""
	rows = fetch_rows(
		conn, f"SHOW CREATE TRIGGER {quote_identifier(schema)}.{quote_identifier(name)}", {},
	)
	row = rows[0] if rows else {}
	return str(row.get("SQL Original Statement") or row.get("Create Trigger") or "")


# MySQL's constraint types, in Rey's words.
_CONSTRAINT_KIND: dict[str, str] = {
	"PRIMARY KEY": "primary_key", "FOREIGN KEY": "foreign_key", "UNIQUE": "unique", "CHECK": "check",
}


def constraint_catalog(
	conn: Any, schema: str, table: str, name: str, *, database_name: str = "",
) -> dict[str, Any]:
	"""One constraint on one table as MySQL's catalog states it.

	``database_name`` is accepted and not used: a MySQL database is the schema
	(backlog 727; SQL Server's reads use it).

	A metadata primitive: what the server says, not DDL. Columns and the
	columns they reference in key order. Empty when the table has no such
	constraint.

	Returns:
		``{"kind", "columns", "referenced_schema", "referenced_table",
		"referenced_columns", "check"}``.
	"""
	params = {"schema": schema, "table": table, "name": name}
	found = fetch_rows(
		conn,
		"SELECT constraint_type AS constraint_type FROM information_schema.table_constraints "
		"WHERE constraint_schema = :schema AND table_name = :table AND constraint_name = :name",
		params,
	)
	if not found:
		return {}
	kind = str(found[0]["constraint_type"]).upper()
	keys = fetch_rows(
		conn,
		"SELECT column_name AS column_name, referenced_table_schema AS referenced_schema, "
		"referenced_table_name AS referenced_table, referenced_column_name AS referenced_column "
		"FROM information_schema.key_column_usage "
		"WHERE constraint_schema = :schema AND table_name = :table AND constraint_name = :name "
		"ORDER BY ordinal_position",
		params,
	)
	check = None
	if kind == "CHECK":
		clauses = fetch_rows(
			conn,
			"SELECT check_clause AS check_clause FROM information_schema.check_constraints "
			"WHERE constraint_schema = :schema AND constraint_name = :name",
			{"schema": schema, "name": name},
		)
		check = clauses[0]["check_clause"] if clauses else None
	first = keys[0] if keys else {}
	return {
		"kind": _CONSTRAINT_KIND.get(kind, kind.lower()),
		"columns": [str(row["column_name"]) for row in keys if row["column_name"] is not None],
		"referenced_schema": str(first.get("referenced_schema") or ""),
		"referenced_table": str(first.get("referenced_table") or ""),
		"referenced_columns": [
			str(row["referenced_column"]) for row in keys if row["referenced_column"] is not None
		],
		"check": check,
	}


def index_column_catalog(
	conn: Any, schema: str, table: str, index: str, *, database_name: str = "",
) -> dict[str, Any]:
	"""One index on one table as MySQL's catalog states it.

	``database_name`` is accepted and not used: a MySQL database is the schema
	(backlog 727; SQL Server's reads use it).

	A metadata primitive: what the server says, not DDL. Columns in key order.
	MySQL names a primary key's index PRIMARY. Empty when the table has no
	such index.

	Returns:
		``{"unique", "primary", "columns"}``.
	"""
	rows = fetch_rows(
		conn,
		"SELECT non_unique AS non_unique, column_name AS column_name "
		"FROM information_schema.statistics "
		"WHERE table_schema = :schema AND table_name = :table AND index_name = :index "
		"ORDER BY seq_in_index",
		{"schema": schema, "table": table, "index": index},
	)
	if not rows:
		return {}
	return {
		"unique": int(rows[0]["non_unique"]) == 0,
		"primary": index == "PRIMARY",
		"columns": [str(row["column_name"]) for row in rows if row["column_name"] is not None],
	}


def index_definition(
	conn: Any, schema: str, table: str, index: str, catalog: dict[str, Any],
) -> str:
	"""One index's definition, composed from the key columns MySQL's catalog states.

	``catalog`` is what ``index_column_catalog`` stated of it: whether it is unique and its
	key columns in order. MySQL supplies no statement of its own for one.
	"""
	columns = ", ".join(quote_identifier(column) for column in catalog["columns"])
	unique = "UNIQUE " if catalog["unique"] else ""
	return (
		f"CREATE {unique}INDEX {quote_identifier(index)} "
		f"ON {quote_identifier(schema)}.{quote_identifier(table)} ({columns});"
	)


def schema_metadata(
	conn: Any, schema: str, *, database_name: str = "",
    table: str = "",
) -> dict[str, Any]:
	"""The schema's structure facts, in the shape every provider answers (backlog 725).

	``database_name`` is accepted and not used: a MySQL database is the schema
	(backlog 727; SQL Server's reads use it).

	A metadata primitive: tables with their keys, indexes and constraints, and
	views, by name -- read through the SQLAlchemy inspector. No column facts and
	no view definitions; DatabaseSchema.read builds the objects.
	"""
	from rey_lib.db._sqlalchemy import inspect_schema_structure  # noqa: PLC0415

	return inspect_schema_structure(conn, schema, **({"table": table} if table else {}))


def table_column_catalog(
	conn: Any, schema: str, table: str, *, database_name: str = "",
) -> list[dict[str, Any]] | None:
	"""One table's or view's columns as MySQL's catalog states them, in column order.

	``database_name`` is accepted and not used: a MySQL database is the schema
	(backlog 727; SQL Server's reads use it).

	A metadata primitive (backlog 724): what the server says, not DDL. Each type
	is the declared COLUMN_TYPE (``varchar(12)``, ``int unsigned``). MySQL
	reports a literal default unquoted, so it is returned as SQL text -- a
	literal quoted, an expression default (DEFAULT_GENERATED, CURRENT_TIMESTAMP)
	as it is -- so a column definition written from it is valid. ``None`` when
	the catalog returns no column: a table or view has at least one, so none
	means it is absent or not shown to this connection -- the columns are not
	available, which is not the same as there being none (#3040).

	Returns:
		``{"name", "type", "default", "nullable"}`` per column, or ``None``.
	"""
	rows = fetch_rows(
		conn,
		"SELECT column_name AS name, column_type AS type, column_default AS default_value, "
		"is_nullable AS is_nullable, extra AS extra "
		"FROM information_schema.columns "
		"WHERE table_schema = :schema AND table_name = :table "
		"ORDER BY ordinal_position",
		{"schema": schema, "table": table},
	)
	if not rows:
		return None
	return [
		{
			"name": str(row["name"]),
			"type": str(row["type"]),
			"default": _sql_default(row["default_value"], str(row["extra"] or "")),
			"nullable": str(row["is_nullable"]).upper() == "YES",
		}
		for row in rows
	]


def _sql_default(value: Any, extra: str) -> str | None:
	"""A MySQL column default as SQL text: literals quoted, expressions as they are."""
	if value is None:
		return None
	text = str(value)
	if "DEFAULT_GENERATED" in extra.upper() or text.upper().startswith("CURRENT_TIMESTAMP"):
		return text
	return "'" + text.replace("'", "''") + "'"


def table_exists(conn: Any, catalog: str, schema: str, table: str) -> bool:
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


def schema_definition(conn: Any, schema: str) -> str:
	"""One schema's own definition: made where it is not already there."""
	return f"CREATE SCHEMA IF NOT EXISTS {quote_identifier(schema)};"


def stored_source_definition(conn: Any, definition: str) -> str:
	"""A stored source, ended with a semicolon as MySQL's script is."""
	return definition if definition.endswith(";") else definition + ";"


# What a table's creation statement creates besides the table, as MySQL states it.
_CREATION_INCLUDES: dict[str, bool] = {"constraints": True, "indexes": True}


def table_creation_includes(conn: Any, what: str) -> bool:
	"""Whether a table's creation also creates its ``constraints`` or ``indexes``.

	Raises:
		DatabaseError: When ``what`` is neither.
	"""
	if what not in _CREATION_INCLUDES:
		raise DatabaseError(
			f"whether a mysql table's creation includes its {what} is not stated")
	return _CREATION_INCLUDES[what]


def commits_table_ddl(conn: Any) -> bool:
	"""Whether a table's DDL commits as it runs: MySQL's does, implicitly."""
	return True


def widen_column_statement(conn: Any, table: str, column: str, new_type: str) -> str:
	"""The statement that changes one column of ``table`` to a wider type, in MySQL's form."""
	return f"ALTER TABLE {table} MODIFY COLUMN {quote_identifier(column)} {new_type} NULL"


def create_table_statement(conn: Any, table: str, listed: str) -> str:
	"""The statement that creates ``table`` from its column lines, one tab-indented each.

	The head is written by SQLAlchemy's table-creation construct, as every provider that rule
	147 does not exempt states it.
	"""
	from rey_lib.db._sqlalchemy import table_statement_head

	return f"{table_statement_head(table)} (\n\t{listed}\n)"


def drop_table_statement(conn: Any, table: str) -> str:
	"""The statement that drops ``table`` itself, with no CASCADE."""
	return f"DROP TABLE {table}"


def delete_rows_statement(conn: Any, table: str) -> str:
	"""The statement that removes every row of ``table``, written by SQLAlchemy's construct."""
	from rey_lib.db._sqlalchemy import delete_statement

	return delete_statement(table)


def open_statement(conn: Any, relation: str, columns: list[str]) -> str:
	"""The statement that opens a relation: on every column, or on those named, one a line."""
	if not columns:
		return f"SELECT * FROM {relation};"
	listed = ",\n    ".join(columns)
	return f"SELECT\n    {listed}\nFROM {relation};"


def replace_table_plan(
	conn: Any, *, table: str, source: str, name: str, retired: str, local_source: str,
	staging_catalog: str, new_name: str,
) -> tuple[str, list[str], list[str]]:
	"""The statements that put ``source`` in the place of ``table``, as MySQL does it.

	MySQL swaps both names in one rename; the retired table is dropped afterwards, as a
	follow-up whose failure is reported apart from the swap.
	"""
	swap = f"RENAME TABLE {table} TO {retired}, {source} TO {table}"
	return "each", [swap], [f"DROP TABLE {retired}"]


def view_native_definition(conn: Any, schema: str, view: str) -> str:
	"""The CREATE VIEW statement MySQL itself reports (SHOW CREATE VIEW).

	A metadata primitive (backlog 698): retrieved, never composed here. Empty
	when there is none.
	"""
	rows = fetch_rows(
		conn, f"SHOW CREATE VIEW {quote_identifier(schema)}.{quote_identifier(view)}", {},
	)
	return str((rows[0] if rows else {}).get("Create View") or "")


def column_states_null(conn: Any) -> bool:
	"""Whether a nullable column's definition says NULL: MySQL's does."""
	return True


def view_definition(conn: Any, schema: str, view: str) -> str:
	"""One view's own DDL: the whole statement MySQL reports, ended with a semicolon."""
	return view_native_definition(conn, schema, view).rstrip() + ";"


def replace_rows_plan(
	conn: Any, table: str, source: str, listed: str,
) -> tuple[str, list[str], list[str]]:
	"""The statements that replace ``table``'s rows with ``source``'s, as MySQL does it.

	``table`` and ``source`` are quoted references and ``listed`` the quoted column list.
	Returns ``(mode, statements, undo)``. The connection is transactional, so the removal and
	the copy are run in turn and committed together, or rolled back together by the
	connection: there is no statement to undo with.
	"""
	from rey_lib.db._sqlalchemy import row_replacement_statements

	removal, copy = row_replacement_statements(table, source, listed)
	return "committed", [removal, copy], []


def load_sql(name: str) -> str:
	_require_init()

	if name not in _SQL:
		raise ConfigError(
			f"SQL query '{name}' not found. "
			f"Available: {sorted(_SQL.keys())}"
		)

	return _SQL[name]


def is_truncation_error(exc: Exception) -> bool:
	return _is_mysql_error(exc, _TRUNCATION_ERROR)


def _require_init() -> None:
	if _sql_dir is None:
		raise StateError("mysql_utils.init_db() must be called before using the database.")


def _connect_with_retry(db_cfg: Any, timeout: int, *, ctx: Any = None) -> Any:
	last_exc: Exception | None = None

	for attempt in range(1, _MAX_CONNECT_ATTEMPTS + 1):
		try:
			from rey_lib.db._sqlalchemy import open_connection

			conn = open_connection(
				"mysql",
				"mysql+mysqlconnector",
				host=str(db_cfg.host),
				port=int(getattr(db_cfg, "port", 3306)),
				database=str(db_cfg.database),
				username=str(getattr(db_cfg, "username", "")),
				# Resolved as the connection is opened; a retry resolves it
				# again rather than reusing what it read. A secret field: empty
				# means none, anything else is a secret reference (#1532).
				password=SecretResolver.for_context(ctx).resolve_optional(
					getattr(db_cfg, "password", None),
					owner=f"connection '{getattr(db_cfg, 'name', '<unnamed>')}' password",
				) or "",
				connect_args={
					"connection_timeout": timeout,
					"autocommit": False,
					"allow_local_infile": bool(
						getattr(db_cfg, "allow_local_infile", False)
					),
				},
			)

			_logger.debug(
				"MySQL connected (attempt %d of %d).",
				attempt,
				_MAX_CONNECT_ATTEMPTS,
			)

			return conn

		except Exception as exc:
			last_exc = exc

			if attempt < _MAX_CONNECT_ATTEMPTS:
				delay = _CONNECT_BACKOFF_BASE * (2 ** (attempt - 1))

				_logger.warning(
					"Connection attempt %d/%d failed — retrying in %.1fs: %s",
					attempt,
					_MAX_CONNECT_ATTEMPTS,
					delay,
					exc,
				)

				time.sleep(delay)

	raise DatabaseError(
		f"MySQL connection failed after {_MAX_CONNECT_ATTEMPTS} attempts."
	) from last_exc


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


def _is_mysql_error(exc: Exception, error_code: int) -> bool:
	original = getattr(exc, "orig", exc)
	if not isinstance(original, MySQLError):
		return False

	errno = getattr(original, "errno", None)

	if errno == error_code:
		return True

	return str(error_code) in str(original)


def _validate_identifier(name: str, label: str) -> None:
	if not re.fullmatch(r"[\w]+", name):
		raise DatabaseError(
			f"Invalid MySQL identifier for {label}: '{name}'. "
			f"Only alphanumeric characters and underscores are permitted."
		)


def get_current_database(conn: Any) -> str:
	"""Return the current MySQL database."""
	from rey_lib.db._sqlalchemy import core_connection
	from sqlalchemy import text

	value = core_connection(conn).execute(text("SELECT DATABASE()")).scalar()
	return str(value) if value else ""


def object_capabilities(conn: Any) -> dict[str, frozenset[str]]:
	"""What MySQL does with each kind of object: the one statement of it (#3040).

	``inventory`` is the kinds its inventory emits, in the canonical vocabulary: a kind that
	is not there is one it does not list, and is unsupported where it would otherwise read as
	an object that is not there. ``definition`` is the kinds a definition is given for, and
	``create`` and ``drop`` the kinds a database object creates and drops by its statement.
	A provider's own statement, not the object model's: coverage is not widened by it.
	"""
	listed = frozenset({
		"schemas", "tables", "indexes", "constraints", "primary_keys", "foreign_keys",
		"views", "procedures", "functions", "triggers",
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
	conn: Any,
	database: str | None = None,
	kinds: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
	"""Return exportable MySQL objects and discoverable dependencies.

	``kinds`` is the filter the adapter passes for a targeted lookup (#3040); this provider
	answers every kind, and each database object type claims its own entries.
	"""
	del kinds
	db_name = database or get_current_database(conn)
	from rey_lib.db._sqlalchemy import inspect_schema

	metadata = inspect_schema(conn, db_name)
	objects: list[dict[str, Any]] = [
		{
			"database": db_name,
			"object_type": "schema",
			"schema": db_name,
			"name": db_name,
			# A schema's DDL names no object: known empty (#3040).
			"dependencies": [],
		}
	]
	for table_metadata in metadata["tables"]:
		table_name = str(table_metadata["name"])
		dependency = {
			"object_type": "table",
			"schema": db_name,
			"name": table_name,
		}
		objects.append(
			{
				"database": db_name,
				"object_type": "table",
				"schema": db_name,
				"name": table_name,
				# What a table's definition names is not read here: not available, and not
				# known to be none (#3040).
				"dependencies": None,
			}
		)
		for index in table_metadata["indexes"]:
			name = str(index.get("name") or "")
			if name:
				objects.append(
					{
						"database": db_name,
						"object_type": "index",
						"schema": db_name,
						"name": name,
						"table": table_name,
						"dependencies": [dict(dependency)],
					}
				)
		constraints = [("primary_key", table_metadata["primary_key"])]
		constraints.extend(("foreign_key", entry) for entry in table_metadata["foreign_keys"])
		constraints.extend(("unique", entry) for entry in table_metadata["unique_constraints"])
		for kind, constraint in constraints:
			name = str(constraint.get("name") or "")
			if name:
				# A key is defined on its table, and a foreign key refers to another: both
				# are stated by what the inspector reports of the key (#3040).
				stated = [dict(dependency)]
				if kind == "foreign_key" and constraint.get("referred_table"):
					stated.append({
						"object_type": "table",
						"schema": str(constraint.get("referred_schema") or db_name),
						"name": str(constraint["referred_table"]),
					})
				objects.append(
					{
						"database": db_name,
						"object_type": "constraint",
						"schema": db_name,
						"name": name,
						"table": table_name,
						"kind": kind,
						"dependencies": sorted(stated, key=lambda one: (one["schema"], one["name"])),
					}
				)
	for view in metadata["views"]:
		view_name = str(view["name"])
		objects.append(
			{
				"database": db_name,
				"object_type": "view",
				"schema": db_name,
				"name": view_name,
				# MySQL's usage tables list only what the caller holds some privilege on, so a
				# query that succeeds does not show what a view reads: not available, and not
				# known to be none (#3040).
				"dependencies": None,
			}
		)

	# Inspector has no routines/triggers API; retain the narrow catalog fallback.
	cursor = conn.cursor(dictionary=True)
	try:
		cursor.execute(
			"""
			SELECT CASE routine_type WHEN 'PROCEDURE' THEN 'procedure' ELSE 'function' END AS object_type,
				routine_schema AS schema_name, routine_name AS object_name, NULL AS table_name
			FROM information_schema.routines WHERE routine_schema = %s
			UNION ALL
			SELECT 'trigger', trigger_schema, trigger_name, event_object_table
			FROM information_schema.triggers WHERE trigger_schema = %s
			""",
			[db_name, db_name],
		)
		for row in cursor.fetchall():
			objects.append(
				{
					"database": db_name,
					"object_type": str(row["object_type"]),
					"schema": str(row["schema_name"]),
					"name": str(row["object_name"]),
					# A trigger's table: with schema and name, its identity (695).
					**({"table": str(row["table_name"])} if row["table_name"] is not None else {}),
					# MySQL records the table a trigger is on and nothing of what its body, or
					# a routine's, names: what is recorded is not the whole of it (#3040).
					"dependencies": None,
				}
			)
	finally:
		cursor.close()

	unique = {
		(str(obj["object_type"]), str(obj["schema"]), str(obj["name"])): obj
		for obj in objects
	}
	return [unique[key] for key in sorted(unique)]


_ROUTINE_TYPES: dict[str, str] = {"procedure": "PROCEDURE", "function": "FUNCTION"}


def list_routines(
	conn: Any,
	catalog: str,
	schema: str | None,
	kind: str,
) -> list[dict[str, Any]]:
	"""Return one routine kind from information_schema.

	MySQL does not overload routines, so a name is unique within its schema and
	the returned signature is always empty. It is present because the shared
	routine record carries it, not because MySQL needs one to address a routine.
	"""
	routine_type = _ROUTINE_TYPES.get(kind)
	if routine_type is None:
		raise DatabaseError(f"mysql_utils: unsupported routine kind '{kind}'.")

	target_schema = schema or catalog
	cursor = conn.cursor(dictionary=True)
	try:
		cursor.execute(
			"""
			SELECT routine_schema AS schema_name, routine_name AS routine_name
			FROM information_schema.routines
			WHERE routine_type = %s AND routine_schema = %s
			ORDER BY routine_schema, routine_name
			""",
			[routine_type, target_schema],
		)
		rows = cursor.fetchall()
		# The parameters (backlog 747). Ordinal 0 is a function's return value,
		# not a parameter. MySQL routine parameters take no defaults.
		cursor.execute(
			"""
			SELECT specific_name AS routine_name, ordinal_position AS ordinal,
			       parameter_name AS parameter_name, parameter_mode AS mode,
			       dtd_identifier AS data_type
			FROM information_schema.parameters
			WHERE routine_type = %s AND specific_schema = %s AND ordinal_position > 0
			ORDER BY specific_name, ordinal_position
			""",
			[routine_type, target_schema],
		)
		parameter_rows = cursor.fetchall()
	finally:
		cursor.close()

	parameters: dict[str, list[dict[str, Any]]] = {}
	for row in parameter_rows:
		parameters.setdefault(str(row["routine_name"]), []).append({
			"name": str(row["parameter_name"] or ""),
			"ordinal": int(row["ordinal"]),
			"type": str(row["data_type"] or ""),
			"mode": str(row["mode"] or "IN"),
			"has_default": False,
			"default": None,
		})

	return [
		{
			"schema": str(row["schema_name"]),
			"name": str(row["routine_name"]),
			"signature": "",
			"parameters": parameters.get(str(row["routine_name"]), []),
			# A MySQL function answers one value, never rows (backlog 822).
			"returns_rows": False,
		}
		for row in rows
	]


def get_routine_definition(
	conn: Any,
	catalog: str,
	schema: str,
	name: str,
	signature: str,
	kind: str,
) -> str:
	"""Return one routine's definition through SHOW CREATE.

	SHOW CREATE takes no parameters, so both identifiers are validated before
	they are quoted into the statement. The signature is not part of a MySQL
	routine's address and takes no part in resolving one.
	"""
	routine_type = _ROUTINE_TYPES.get(kind)
	if routine_type is None:
		raise DatabaseError(f"mysql_utils: unsupported routine kind '{kind}'.")

	target_schema = schema or catalog
	_validate_identifier(target_schema, "routine schema")
	_validate_identifier(name, "routine name")

	cursor = conn.cursor(dictionary=True)
	try:
		cursor.execute(f"SHOW CREATE {routine_type} `{target_schema}`.`{name}`")
		row = cursor.fetchone() or {}
	finally:
		cursor.close()

	definition = row.get(f"Create {routine_type.capitalize()}")
	if not definition:
		raise DatabaseError(
			f"mysql_utils: {kind} not found: {target_schema}.{name}"
		)
	return str(definition).rstrip() + ";"
