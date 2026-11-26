"""DatabaseTable's one-row and targeted DML (backlog database.table_dml_surface).

``insert``, ``update`` and ``delete`` sit beside ``bulk_insert`` and
``delete_all_rows``: DatabaseTable owns the operation, DBAdapter dispatches the
construction, each provider builds its statement and binding as it always has,
and the statement is executed through ``DatabaseQuery.run`` (#1687).

DuckDB runs for real, in memory, through every layer. PostgreSQL and MySQL are
asserted on the SQLAlchemy statement they build and on its execution against a
recording session; SQL Server on the text and parameters its cursor receives
through the adapter. No server is opened for those.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from rey_lib.db import mysql_utils, postgres_utils, sqlserver_utils
from rey_lib.db.database_objects import DatabaseObjectIdentity, DatabaseTable
from rey_lib.errors.error_utils import DatabaseError

_SETUP = Path(__file__).parent / "sql" / "database_table_dml.sql"


def _identity(name: str, schema: str = "main") -> DatabaseObjectIdentity:
    return DatabaseObjectIdentity(connection="test", catalog="", schema=schema, name=name)


@pytest.fixture
def duck() -> Any:
    """An in-memory DuckDB holding the DML test tables."""
    conn = duckdb.connect()
    for statement in _SETUP.read_text(encoding="utf-8").split(";"):
        if statement.strip():
            conn.execute(statement)
    yield conn
    conn.close()


def _rows(conn: Any, table: str) -> list[tuple]:
    return sorted(conn.table(f"main.{table}").fetchall(), key=lambda row: row[0])


class TestThroughAllThreeLayers:
    """DatabaseTable -> DBAdapter -> duckdb_utils, against a real database."""

    def test_insert_returns_the_generated_key(self, duck: Any) -> None:
        first = DatabaseTable.insert(duck, _identity("event"), {"kind": "a", "note": "one"})
        second = DatabaseTable.insert(duck, _identity("event"), {"kind": "b", "note": "two"})

        assert (first, second) == (1, 2)
        assert [row[:3] for row in _rows(duck, "event")] == [(1, "a", "one"), (2, "b", "two")]

    def test_insert_returns_a_supplied_key(self, duck: Any) -> None:
        assert DatabaseTable.insert(duck, _identity("event"), {"event_id": 40, "kind": "a"}) == 40

    def test_a_mapping_is_bound_as_json(self, duck: Any) -> None:
        key = DatabaseTable.insert(duck, _identity("event"), {"payload": {"x": [1, 2]}})

        stored = dict((row[0], row[3]) for row in _rows(duck, "event"))[key]
        assert json.loads(stored) == {"x": [1, 2]}

    def test_update_changes_only_matching_rows_and_counts_them(self, duck: Any) -> None:
        for kind in ("a", "a", "b"):
            DatabaseTable.insert(duck, _identity("event"), {"kind": kind})

        changed = DatabaseTable.update(duck, _identity("event"), {"note": "seen"}, {"kind": "a"})

        assert changed == 2
        assert [(row[1], row[2]) for row in _rows(duck, "event")] == [
            ("a", "seen"), ("a", "seen"), ("b", None),
        ]

    def test_criteria_are_all_required_and_none_matches_null(self, duck: Any) -> None:
        DatabaseTable.insert(duck, _identity("event"), {"kind": "a", "note": None})
        DatabaseTable.insert(duck, _identity("event"), {"kind": "a", "note": "x"})

        assert DatabaseTable.update(
            duck, _identity("event"), {"note": "was null"}, {"kind": "a", "note": None},
        ) == 1
        assert DatabaseTable.delete(duck, _identity("event"), {"kind": "a", "note": "x"}) == 1
        assert [(row[1], row[2]) for row in _rows(duck, "event")] == [("a", "was null")]

    def test_delete_counts_the_rows_it_removed(self, duck: Any) -> None:
        for kind in ("a", "b", "b"):
            DatabaseTable.insert(duck, _identity("event"), {"kind": kind})

        assert DatabaseTable.delete(duck, _identity("event"), {"kind": "b"}) == 2
        assert DatabaseTable.delete(duck, _identity("event"), {"kind": "z"}) == 0
        assert [row[1] for row in _rows(duck, "event")] == ["a"]

    @pytest.mark.parametrize("table, count", [("no_key", 0), ("two_keys", 2)])
    def test_insert_needs_exactly_one_primary_key_column(
        self, duck: Any, table: str, count: int,
    ) -> None:
        with pytest.raises(DatabaseError, match=f"has {count} primary-key column"):
            DatabaseTable.insert(duck, _identity(table), {"a": 1})


class TestTheTableRefusesWhatItNeverDoes:
    """Semantic refusals, before any provider is asked."""

    @pytest.mark.parametrize("call", [
        lambda: DatabaseTable.insert(None, _identity("event"), {}, adapter=object()),
        lambda: DatabaseTable.update(None, _identity("event"), {}, {"kind": "a"}, adapter=object()),
        lambda: DatabaseTable.update(None, _identity("event"), {"kind": "a"}, {}, adapter=object()),
        lambda: DatabaseTable.delete(None, _identity("event"), {}, adapter=object()),
    ])
    def test_empty_values_or_criteria_are_refused(self, call: Any) -> None:
        with pytest.raises(DatabaseError):
            call()


class _Adapter:
    """Records what DatabaseTable asks the adapter to build, and what it then executes."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.executed: list[tuple] = []

    def insert(self, *args: Any) -> tuple[Any, Any]:
        self.calls.append(("insert", *args))
        return "built insert", ["i"]

    def update(self, *args: Any) -> tuple[Any, Any]:
        self.calls.append(("update", *args))
        return "built update", ["u"]

    def delete(self, *args: Any) -> tuple[Any, Any]:
        self.calls.append(("delete", *args))
        return "built delete", ["d"]

    def execute_statements(self, _conn: Any, statement: Any, *, params: Any, limit: Any,
                           result_mode: str, commit: bool, offset: Any, order_by: Any,
                           filters: Any, read_only: bool, inserted_key: bool,
                           batch_size: Any) -> list:
        """DatabaseQuery.run's dispatch (#1687): the built statement, as it was built."""
        from rey_lib.db.database_query import StatementResult

        self.executed.append((statement, params, inserted_key, commit))
        if inserted_key:
            return [StatementResult(columns=["id"], rows=[{"id": 7}], row_count=1)]
        return [StatementResult(columns=[], rows=[], row_count=3)]


class TestTheProviderBuildsAndRunExecutes:
    """The provider builds the statement; DatabaseQuery.run executes it as built (#1687)."""

    def test_each_operation_is_built_by_the_adapter_and_executed_through_run(self) -> None:
        adapter = _Adapter()
        identity = DatabaseObjectIdentity(connection="c", catalog="db", schema="s", name="t")

        assert DatabaseTable.insert("conn", identity, {"a": 1}, adapter=adapter) == 7
        assert DatabaseTable.update("conn", identity, {"a": 1}, {"b": 2}, adapter=adapter) == 3
        assert DatabaseTable.delete("conn", identity, {"b": 2}, adapter=adapter) == 3
        assert adapter.calls == [
            ("insert", "conn", "db.s", "t", {"a": 1}),
            ("update", "conn", "db.s", "t", {"a": 1}, {"b": 2}),
            ("delete", "conn", "db.s", "t", {"b": 2}),
        ]
        assert adapter.executed == [
            ("built insert", ["i"], True, False),
            ("built update", ["u"], False, False),
            ("built delete", ["d"], False, False),
        ]


class _Result:
    """A SQLAlchemy result: rows where the statement returns them, and its counts."""

    def __init__(self, rows: list[tuple] | None = None, columns: tuple[str, ...] = (),
                 rowcount: int = 0, lastrowid: Any = None) -> None:
        self._rows, self._columns = list(rows or []), columns
        self.rowcount, self.lastrowid = rowcount, lastrowid
        self.returns_rows = bool(columns)

    def keys(self) -> tuple[str, ...]:
        return self._columns

    def fetchmany(self, limit: int) -> list[tuple]:
        return self._rows[:limit]

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def close(self) -> None:
        """Closed once read."""


class _CoreConnection:
    """A SQLAlchemy connection that records the statement instead of executing it."""

    def __init__(self, result: _Result) -> None:
        self.result = result
        self.statements: list[Any] = []

    def execute(self, statement: Any, parameters: Any = None) -> _Result:
        self.statements.append(statement)
        return self.result


def _compiled(statement: Any, dialect: Any) -> tuple[str, dict[str, Any]]:
    compiled = statement.compile(dialect=dialect)
    return str(compiled), dict(compiled.params)


class TestPostgreSQL:
    """SQLAlchemy constructs, built as before; executed on the session as built."""

    @pytest.fixture(autouse=True)
    def _one_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "rey_lib.db._sqlalchemy.inspect_primary_key", lambda _c, _s, _t: ["run_log_id"],
        )

    def _on(self, monkeypatch: pytest.MonkeyPatch, result: _Result) -> _CoreConnection:
        recorder = _CoreConnection(result)
        monkeypatch.setattr("rey_lib.db._sqlalchemy.core_connection", lambda _conn: recorder)
        return recorder

    def test_insert_builds_its_statement_with_returning(self) -> None:
        from psycopg.types.json import Jsonb
        from sqlalchemy.dialects import postgresql

        statement, params = postgres_utils.insert(
            None, "control", "run_log", {"message": "m", "info": {"logger": "x"}},
        )

        sql, bound = _compiled(statement, postgresql.dialect())
        assert params == {}
        assert "RETURNING control.run_log.run_log_id" in sql
        assert bound["message"] == "m"
        assert isinstance(bound["info"], Jsonb)

    def test_the_built_insert_runs_as_built_and_answers_its_key(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorder = self._on(monkeypatch, _Result([(11,)], ("run_log_id",), rowcount=1))
        statement, params = postgres_utils.insert(None, "control", "run_log", {"message": "m"})

        (answer,) = postgres_utils.execute_statements(
            None, statement, params=params, limit=1, inserted_key=True,
        )

        assert recorder.statements == [statement]
        assert answer.rows == [{"run_log_id": 11}]

    def test_update_and_delete_bind_criteria_and_count(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from sqlalchemy.dialects import postgresql

        self._on(monkeypatch, _Result(rowcount=4))
        update, _ = postgres_utils.update(None, "s", "t", {"a": 1}, {"b": 2, "c": None})
        delete, _ = postgres_utils.delete(None, "s", "t", {"b": 2})

        update_sql, update_params = _compiled(update, postgresql.dialect())
        delete_sql, delete_params = _compiled(delete, postgresql.dialect())
        assert "s.t.c IS NULL" in update_sql
        assert sorted(update_params.values(), key=str) == [1, 2]
        assert list(delete_params.values()) == [2]
        assert "WHERE s.t.b =" in delete_sql
        for built in (update, delete):
            (answer,) = postgres_utils.execute_statements(None, built, params={}, limit=1)
            assert answer.row_count == 4

    def test_a_table_without_one_key_column_is_refused(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "rey_lib.db._sqlalchemy.inspect_primary_key", lambda _c, _s, _t: ["a", "b"],
        )
        with pytest.raises(DatabaseError, match="has 2 primary-key column"):
            postgres_utils.insert(None, "s", "t", {"a": 1})


class TestMySQL:
    """SQLAlchemy constructs, built as before; the driver reports the generated key."""

    @pytest.fixture
    def core(self, monkeypatch: pytest.MonkeyPatch) -> _CoreConnection:
        recorder = _CoreConnection(_Result(rowcount=5, lastrowid=21))
        monkeypatch.setattr("rey_lib.db._sqlalchemy.core_connection", lambda _conn: recorder)
        monkeypatch.setattr(
            "rey_lib.db._sqlalchemy.inspect_primary_key", lambda _c, _s, _t: ["id"],
        )
        return recorder

    def test_insert_answers_the_generated_or_supplied_key(self, core: _CoreConnection) -> None:
        from sqlalchemy.dialects import mysql

        generated, _ = mysql_utils.insert(None, "s", "t", {"a": 1, "doc": {"k": 1}})
        supplied, _ = mysql_utils.insert(None, "s", "t", {"id": 9, "a": 1})

        assert _compiled(generated, mysql.dialect())[1] == {"a": 1, "doc": json.dumps({"k": 1})}
        for built, key in ((generated, 21), (supplied, 9)):
            (answer,) = mysql_utils.execute_statements(
                None, built, params={}, limit=1, inserted_key=True,
            )
            assert answer.rows == [{"id": key}]

    def test_update_and_delete_count(self, core: _CoreConnection) -> None:
        for built, _ in (mysql_utils.update(None, "s", "t", {"a": 1}, {"b": 2}),
                         mysql_utils.delete(None, "s", "t", {"b": 2})):
            (answer,) = mysql_utils.execute_statements(None, built, params={}, limit=1)
            assert answer.row_count == 5


class _Cursor:
    """A pyodbc cursor: what it executed, and the one result it holds."""

    def __init__(self, fetched: list[tuple], rowcount: int, column: str = "") -> None:
        self.fetched, self.rowcount = fetched, rowcount
        self.description = [(column,)] if column else None
        self.executed: list[tuple[str, list[Any]]] = []
        self.closed = False

    def execute(self, sql: str, params: list[Any] | None = None) -> None:
        self.executed.append((sql, params))

    def fetchmany(self, limit: int) -> list[tuple]:
        return self.fetched[:limit]

    def nextset(self) -> bool:
        return False

    def close(self) -> None:
        self.closed = True


class _OdbcConnection:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def cursor(self) -> _Cursor:
        return self._cursor


class TestSQLServer:
    """Provider SQL text with positional values, built as before; run on the DBAPI cursor."""

    @pytest.fixture(autouse=True)
    def _one_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sqlserver_utils, "schema_metadata", lambda _c, _s: {"tables": [
            {"name": "t", "primary_key": {"constrained_columns": ["id"]}},
        ]})

    @pytest.fixture
    def adapter(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        from rey_lib.db.db_adapter import DBAdapter

        monkeypatch.setattr(DBAdapter, "_provider_for_conn", lambda _self, _conn: "sqlserver")
        return DBAdapter()

    def test_insert_binds_values_and_reads_the_output_key(self, adapter: Any) -> None:
        cursor = _Cursor(fetched=[(33,)], rowcount=1, column="id")

        key = DatabaseTable.insert(
            _OdbcConnection(cursor), _identity("t", "s"), {"a": 1, "doc": {"k": 1}}, adapter,
        )

        sql, params = cursor.executed[0]
        assert key == 33
        assert "OUTPUT INSERTED.[id]" in sql
        assert params == [1, json.dumps({"k": 1})]
        assert cursor.closed

    def test_update_and_delete_bind_criteria_and_count(self, adapter: Any) -> None:
        cursor = _Cursor(fetched=[], rowcount=6)
        conn = _OdbcConnection(cursor)

        assert DatabaseTable.update(
            conn, _identity("t", "s"), {"a": 1}, {"b": 2, "c": None}, adapter,
        ) == 6
        assert DatabaseTable.delete(conn, _identity("t", "s"), {"b": 2}, adapter) == 6

        update_sql, update_params = cursor.executed[0]
        assert "[c] IS NULL" in update_sql
        assert update_params == [1, 2]
        assert cursor.executed[1][1] == [2]

    def test_a_table_without_one_key_column_is_refused(self) -> None:
        with pytest.raises(DatabaseError, match="has 0 primary-key column"):
            sqlserver_utils.insert(_OdbcConnection(_Cursor([], 0)), "s", "missing", {"a": 1})
