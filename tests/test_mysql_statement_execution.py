"""MySQL executes on its SQLAlchemy session; the transaction stays the caller's (#1686).

No MySQL server is available here. The session contract is held on a real
SQLAlchemy Connection inside the real ReyConnection handle, over a SQLite file
(which, like MySQL as Rey opens it, is not autocommit): the statement runs
through ``exec_driver_sql`` on the session, the session holds the transaction
it began, and only the caller's ``commit`` or ``rollback`` ends it. MySQL's own
quoting is used, which SQLite also reads. This is not live MySQL verification.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Iterator

import pytest
from sqlalchemy import create_engine

from rey_lib.db._sqlalchemy import ReyConnection, core_connection
from rey_lib.db.database_objects import DatabaseObjectIdentity, DatabaseTable
from rey_lib.db.database_query import DatabaseQuery
from rey_lib.db.db_adapter import DBAdapter
from rey_lib.errors.error_utils import DatabaseError, UnsupportedDatabaseCapabilityError

_SQL = Path(__file__).parent / "fixtures" / "mysql_session_1686"


def _text(name: str) -> str:
    """One fixture statement."""
    return (_SQL / f"{name}.sql").read_text()


@pytest.fixture
def database(tmp_path: Path) -> Path:
    """A database file holding t(v) = 1, 2, 3, committed."""
    path = tmp_path / "session.db"
    with sqlite3.connect(path) as setup:
        setup.execute(_text("create"))
        setup.execute(_text("fill"))
        setup.execute(_text("keyed"))
    return path


@pytest.fixture
def conn(database: Path) -> Iterator[ReyConnection]:
    """The Rey handle as MySQL's is: provider mysql over a SQLAlchemy Engine."""
    handle = ReyConnection("mysql", create_engine(f"sqlite:///{database}"))
    yield handle
    handle.close()


def _committed_count(database: Path) -> int:
    """What another session sees: only what was committed."""
    with sqlite3.connect(database) as other:
        return int(other.execute(_text("count")).fetchone()[0])


def _table() -> DatabaseObjectIdentity:
    return DatabaseObjectIdentity(connection="c", catalog="", schema="main", name="t")


def test_a_table_statement_runs_on_the_session_and_its_count_is_returned(
    conn: ReyConnection, database: Path,
) -> None:
    assert DatabaseTable.delete_all_rows(conn, _table(), DBAdapter()) == 3
    # The session began and holds the transaction; nothing is committed yet.
    assert core_connection(conn).in_transaction()
    assert _committed_count(database) == 3


def test_the_callers_commit_ends_the_sessions_transaction(
    conn: ReyConnection, database: Path,
) -> None:
    DatabaseTable.delete_all_rows(conn, _table(), DBAdapter())

    conn.commit()

    assert not core_connection(conn).in_transaction()
    assert _committed_count(database) == 0


def test_the_callers_rollback_undoes_the_statement(
    conn: ReyConnection, database: Path,
) -> None:
    DatabaseTable.delete_all_rows(conn, _table(), DBAdapter())

    conn.rollback()

    assert _committed_count(database) == 3
    assert list(DatabaseQuery(_text("count")).rows(conn)) == [{"n": 3}]


def test_a_query_answers_its_rows_up_to_the_limit(conn: ReyConnection) -> None:
    (bounded,) = DatabaseQuery(_text("values")).run(conn, limit=2)
    (whole,) = DatabaseQuery(_text("values")).run(conn)

    assert bounded.columns == ["v"] and bounded.rows == [{"v": 1}, {"v": 2}]
    assert whole.rows == [{"v": 1}, {"v": 2}, {"v": 3}]


@pytest.mark.parametrize("query, bounds", [
    (DatabaseQuery("fill", {"v": 1}), {}),
    (DatabaseQuery("fill"), {"result_mode": "scalar_result"}),
    (DatabaseQuery("fill"), {"result_mode": "no_return"}),
    (DatabaseQuery("fill"), {"commit": True}),
])
def test_what_mysql_does_not_execute_is_declined_before_anything_runs(
    conn: ReyConnection, database: Path, query: DatabaseQuery, bounds: dict[str, Any],
) -> None:
    statement = DatabaseQuery(_text(query.statement), dict(query.params))

    with pytest.raises(UnsupportedDatabaseCapabilityError):
        statement.run(conn, **bounds)

    assert not core_connection(conn).in_transaction()
    assert _committed_count(database) == 3


def test_a_failure_is_a_database_error_and_the_caller_can_roll_back(
    conn: ReyConnection,
) -> None:
    with pytest.raises(DatabaseError, match="mysql_utils: execution failed"):
        DatabaseQuery(_text("missing")).run(conn)

    conn.rollback()
    assert list(DatabaseQuery(_text("count")).rows(conn)) == [{"n": 3}]


def _keyed() -> DatabaseObjectIdentity:
    return DatabaseObjectIdentity(connection="c", catalog="", schema="main", name="k")


def test_a_built_insert_answers_the_generated_and_the_supplied_key_on_the_session(
    conn: ReyConnection,
) -> None:
    """MySQL builds the insert as before; run executes it on the session (#1687)."""
    assert DatabaseTable.insert(conn, _keyed(), {"a": "x"}, DBAdapter()) == 1
    assert DatabaseTable.insert(conn, _keyed(), {"id": 40, "a": "y"}, DBAdapter()) == 40
    assert core_connection(conn).in_transaction()

    conn.rollback()

    assert list(DatabaseQuery(_text("keyed_count")).rows(conn)) == [{"n": 0}]


def test_a_built_update_and_delete_count_and_the_callers_commit_keeps_them(
    conn: ReyConnection, database: Path,
) -> None:
    assert DatabaseTable.update(conn, _table(), {"v": 9}, {"v": 2}, DBAdapter()) == 1
    assert DatabaseTable.delete(conn, _table(), {"v": 9}, DBAdapter()) == 1
    assert _committed_count(database) == 3

    conn.commit()

    assert _committed_count(database) == 2
