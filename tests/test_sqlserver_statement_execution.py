"""SQL Server executes for itself, so its native bulk path stays its own (#1688).

No server is available here: the pyodbc cursor is a recording stand-in. What is
held is what SQL Server's execute_statements hands the driver -- fast_executemany
on a batch, one execute otherwise, every result it exposes -- through
DatabaseQuery.run and DatabaseTable. This is not live SQL Server verification.
"""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("pyodbc")

from rey_lib.db.database_objects import DatabaseObjectIdentity, DatabaseTable  # noqa: E402
from rey_lib.db.database_query import DatabaseQuery  # noqa: E402
from rey_lib.db.db_adapter import DBAdapter  # noqa: E402
from rey_lib.errors.error_utils import UnsupportedDatabaseCapabilityError  # noqa: E402


class _Cursor:
    """A pyodbc cursor: what it was asked to do, and the result sets it holds."""

    def __init__(self, sets: list[tuple[list[str], list[tuple]]] | None = None) -> None:
        self.sets, self.at = list(sets or [([], [])]), 0
        self.fast_executemany = False
        self.executed: list[tuple[str, Any]] = []
        self.many: list[tuple[str, list, bool]] = []
        self.rowcount = -1
        self.closed = False

    @property
    def description(self) -> Any:
        columns = self.sets[self.at][0]
        return [(name,) for name in columns] if columns else None

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))

    def executemany(self, sql: str, rows: list) -> None:
        self.many.append((sql, list(rows), self.fast_executemany))

    def fetchmany(self, size: int) -> list[tuple]:
        return self.sets[self.at][1][:size]

    def nextset(self) -> bool:
        if self.at + 1 >= len(self.sets):
            return False
        self.at += 1
        return True

    def close(self) -> None:
        self.closed = True


class _Conn:
    provider = "sqlserver"

    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def cursor(self) -> _Cursor:
        return self._cursor


def test_a_bulk_insert_runs_its_rows_with_fast_executemany(monkeypatch) -> None:
    cursor = _Cursor()
    identity = DatabaseObjectIdentity(connection="c", catalog="", schema="dbo", name="trade")

    inserted = DatabaseTable.bulk_insert(
        _Conn(cursor), identity, [{"a": 1, "b": ""}, {"a": 2, "b": "x"}], ["a", "b"], DBAdapter(),
    )

    assert inserted == 2
    ((_sql, rows, fast),) = cursor.many
    # The provider's own preparation, unchanged: an empty string travels as NULL.
    assert rows == [[1, None], [2, "x"]]
    assert fast is True
    assert cursor.executed == [] and cursor.closed


def test_a_query_answers_every_result_it_exposes() -> None:
    cursor = _Cursor([(["a"], [(1,)]), ([], []), (["b"], [(2,), (3,)])])

    results = DatabaseQuery("any statement").run(_Conn(cursor), limit=10)

    assert [result.rows for result in results] == [[{"a": 1}], [], [{"b": 2}, {"b": 3}]]
    assert cursor.executed == [("any statement", None)]


def test_positional_values_reach_the_driver_as_given() -> None:
    cursor = _Cursor([(["n"], [(1,)])])

    DatabaseQuery("any statement", [5, "x"]).run(_Conn(cursor), limit=1)

    assert cursor.executed == [("any statement", [5, "x"])]


@pytest.mark.parametrize("bounds", [{"commit": True}, {"result_mode": "no_return"},
                                    {"result_mode": "scalar_result"}])
def test_what_sql_server_does_not_execute_is_declined_before_anything_runs(bounds) -> None:
    cursor = _Cursor()

    with pytest.raises(UnsupportedDatabaseCapabilityError):
        DatabaseQuery("any statement").run(_Conn(cursor), **bounds)

    assert cursor.executed == [] and cursor.many == []
