"""DatabaseQuery.run uses DuckDB's caller-owned session and transaction (#1563)."""

import duckdb
import pytest

from rey_lib.db.database_query import DatabaseQuery, StatementResult
from rey_lib.errors.error_utils import DatabaseError


def test_a_script_participates_in_the_callers_transaction():
    with duckdb.connect(":memory:") as conn:
        conn.execute("CREATE TABLE state(value INTEGER)")
        conn.execute("BEGIN TRANSACTION")
        conn.execute("INSERT INTO state VALUES (1)")

        DatabaseQuery("INSERT INTO state VALUES (2); INSERT INTO state VALUES (3)").run(
            conn, limit=1,
        )

        assert conn.execute("SELECT value FROM state ORDER BY value").fetchall() == [(1,), (2,), (3,)]
        conn.execute("ROLLBACK")
        assert conn.execute("SELECT value FROM state").fetchall() == []


def test_a_failed_batch_stops_and_the_caller_can_roll_back_and_reuse_the_connection():
    with duckdb.connect(":memory:") as conn:
        conn.execute("CREATE TABLE state(value INTEGER)")
        conn.execute("BEGIN TRANSACTION")
        with pytest.raises(DatabaseError) as failed:
            DatabaseQuery(
                "INSERT INTO state VALUES (1); SELECT 'private-value'::INTEGER; "
                "INSERT INTO state VALUES (2)"
            ).run(conn, limit=1)
        assert "private-value" not in str(failed.value)
        conn.execute("ROLLBACK")
        assert conn.execute("SELECT value FROM state").fetchall() == []
        assert DatabaseQuery("SELECT 7 AS value").run(conn, limit=1)[0].rows == [{"value": 7}]


def test_results_are_bounded_and_use_the_existing_statement_result():
    with duckdb.connect(":memory:") as conn:
        results = DatabaseQuery("SELECT 99; SELECT range AS value FROM range(5)").run(conn, limit=2)
        # DuckDB exposes the batch's final result, not nextset results.
        assert results == (StatementResult(columns=["value"], rows=[{"value": 0}, {"value": 1}]),)
        assert DatabaseQuery("SELECT 8 AS value").run(conn, limit=1)[0].rows == [{"value": 8}]
