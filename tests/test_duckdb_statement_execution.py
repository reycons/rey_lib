"""DatabaseQuery.run uses DuckDB's caller-owned session and transaction (#1563)."""

from pathlib import Path
from typing import Any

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


#: Statement files for the result-mode and commit cases (#656), kept out of Python.
_SQL = Path(__file__).parent / "fixtures" / "statement_execution_656"


def _sql(name: str) -> str:
    return (_SQL / f"{name}.sql").read_text(encoding="utf-8")


def _count(conn: duckdb.DuckDBPyConnection, table: str) -> int:
    return conn.execute(_sql(f"count_{table}")).fetchone()[0]


def _no_transaction_is_open(conn: duckdb.DuckDBPyConnection) -> bool:
    """DuckDB refuses to begin inside a transaction; beginning answers whether one is open."""
    try:
        conn.execute(_sql("begin"))
    except duckdb.TransactionException:
        return False
    conn.execute(_sql("rollback"))
    return True


def test_no_return_runs_every_statement_and_collects_nothing():
    with duckdb.connect(":memory:") as conn:
        assert DatabaseQuery(_sql("many_statements")).run(conn, result_mode="no_return") == ()
        assert _count(conn, "m") == 6


def test_no_return_still_detects_a_failure_in_a_later_statement():
    with duckdb.connect(":memory:") as conn:
        with pytest.raises(DatabaseError) as failed:
            DatabaseQuery(_sql("later_statement_fails")).run(conn, result_mode="no_return")
        assert "private-value" not in str(failed.value)
        assert _count(conn, "s") == 1  # the statement after the failure never ran


def test_commit_commits_the_owned_transaction():
    """#656: success commits -- the work survives the caller's later rollback."""
    with duckdb.connect(":memory:") as conn:
        DatabaseQuery(_sql("many_statements")).run(conn, result_mode="no_return", commit=True)
        assert _no_transaction_is_open(conn)
        assert _count(conn, "m") == 6


def test_commit_rolls_back_the_whole_text_when_a_later_statement_fails():
    """#656: the same guarantee as PostgreSQL -- the owned transaction's work is undone."""
    with duckdb.connect(":memory:") as conn:
        with pytest.raises(DatabaseError) as failed:
            DatabaseQuery(_sql("later_statement_fails")).run(
                conn, result_mode="no_return", commit=True)
        assert "private-value" not in str(failed.value)
        assert _no_transaction_is_open(conn)
        with pytest.raises(duckdb.CatalogException):
            _count(conn, "s")  # created inside the owned transaction, rolled back


@pytest.mark.parametrize("text, table", [("unclosed_begin", "c"),
                                         ("failing_inside_own_begin", "f")])
def test_a_begin_inside_the_owned_transaction_is_refused_and_rolled_back(text, table):
    """DuckDB refuses a nested BEGIN: the text fails and nothing it did stays."""
    with duckdb.connect(":memory:") as conn:
        with pytest.raises(DatabaseError, match="TransactionException"):
            DatabaseQuery(_sql(text)).run(conn, result_mode="no_return", commit=True)
        assert _no_transaction_is_open(conn)
        with pytest.raises(duckdb.CatalogException):
            _count(conn, table)


def test_work_the_text_commits_itself_stays_committed_after_a_later_failure():
    """No atomicity is claimed past the text's own COMMIT (#656)."""
    with duckdb.connect(":memory:") as conn:
        with pytest.raises(DatabaseError):
            DatabaseQuery(_sql("commit_then_fail")).run(
                conn, result_mode="no_return", commit=True)
        assert _no_transaction_is_open(conn)
        # Row 1 committed by the text's COMMIT; row 2 ran afterwards in DuckDB's
        # autocommit, outside any owned transaction, before the failure.
        assert _count(conn, "k") == 2


def test_commit_refuses_a_caller_transaction_and_leaves_its_work_uncommitted():
    with duckdb.connect(":memory:") as conn:
        conn.execute(_sql("caller_table"))
        conn.execute(_sql("begin"))
        conn.execute(_sql("caller_work"))
        with pytest.raises(DatabaseError, match="already holds a transaction"):
            DatabaseQuery(_sql("many_statements")).run(
                conn, result_mode="no_return", commit=True)
        conn.execute(_sql("rollback"))
        assert _count(conn, "w") == 0  # the caller's work was not committed
        with pytest.raises(duckdb.CatalogException):
            _count(conn, "m")  # the text never ran


class _ConcurrentCommit:
    """The execution's real DuckDB connection; another session commits a conflicting
    row after the text has run and before the execution commits (#656).

    Everything is DuckDB's own: the conflict is a real one, found by DuckDB at the
    execution's COMMIT. This only chooses the moment the other session commits.
    The real DBAdapter dispatches it by the provider it states.
    """

    provider = "duckdb"

    def __init__(self, conn: duckdb.DuckDBPyConnection, other: Any, text: str) -> None:
        self._conn, self._other, self._text = conn, other, text

    def execute(self, sql: str, *args: Any) -> Any:
        result = self._conn.execute(sql, *args)
        if sql == self._text:
            self._other.commit()
        return result

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()


def test_a_failed_commit_rolls_back_the_owned_transaction(tmp_path: Path):
    """#656: DuckDB refuses the COMMIT itself; the owned work is undone and reported."""
    from rey_lib.db.db_adapter import DBAdapter

    with duckdb.connect(str(tmp_path / "conflict.duckdb")) as conn:
        conn.execute(_sql("conflict_table"))
        other = conn.cursor()
        other.execute(_sql("begin"))
        other.execute(_sql("other_insert"))
        text = _sql("owned_conflicting_insert")
        with pytest.raises(DatabaseError, match="TransactionException") as failed:
            DatabaseQuery(text).run(_ConcurrentCommit(conn, other, text),
                                    result_mode="no_return", commit=True,
                                    adapter=DBAdapter())
        assert "duplicate" not in str(failed.value)  # the driver's message is not carried
        assert _no_transaction_is_open(conn)
        # Row 3 was the owned transaction's and is gone; row 2 is the other session's.
        assert [row[0] for row in conn.execute(_sql("cf_ids")).fetchall()] == [1, 2]
        other.close()


def test_results_are_bounded_and_use_the_existing_statement_result():
    with duckdb.connect(":memory:") as conn:
        results = DatabaseQuery("SELECT 99; SELECT range AS value FROM range(5)").run(conn, limit=2)
        # DuckDB exposes the batch's final result, not nextset results.
        assert results == (StatementResult(columns=["value"], rows=[{"value": 0}, {"value": 1}]),)
        assert DatabaseQuery("SELECT 8 AS value").run(conn, limit=1)[0].rows == [{"value": 8}]


_COUNTS = Path(__file__).parent / "fixtures" / "duckdb_count_1686"


def _count_text(name: str) -> str:
    """One fixture statement for the affected-count cases (#1686)."""
    return (_COUNTS / f"{name}.sql").read_text()


def test_a_row_changing_statement_reports_its_affected_count():
    with duckdb.connect(":memory:") as conn:
        DatabaseQuery(_count_text("table")).run(conn, limit=1)
        (filled,) = DatabaseQuery(_count_text("fill")).run(conn, limit=1)
        (updated,) = DatabaseQuery(_count_text("update")).run(conn, limit=1)

        assert (filled.row_count, updated.row_count) == (3, 2)


def test_a_query_whose_column_is_named_count_reports_no_affected_count():
    """A column named Count is a query's answer, not a count of changed rows (#1686)."""
    with duckdb.connect(":memory:") as conn:
        (named,) = DatabaseQuery(_count_text("count_alias")).run(conn, limit=1)
        (plain,) = DatabaseQuery(_count_text("select")).run(conn, limit=1)

        assert named.rows == [{"Count": 41}] and named.row_count is None
        assert plain.row_count is None
