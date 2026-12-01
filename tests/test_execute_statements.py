"""Executing SQL as written, and answering with whatever came back.

The Console used to decide what could run by reading the text: a statement
count taken from a semicolon, a leading-keyword allowlist, a scan for forbidden
words. None of that was ever in this layer, and none of it arrives here now.
What may run is the connected role's answer.

These tests use fakes throughout. Proving that a definition executes must not
mean executing one against a real database.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.db.database_query import StatementResult
from rey_lib.db.db_adapter import DBAdapter
from rey_lib.errors.error_utils import DatabaseError


class _Cursor:
    """A DBAPI cursor answering from a script."""

    def __init__(self, sets: list[tuple[list[str], list[tuple[Any, ...]]]], rowcount: int = -1):
        self._sets = sets
        self._at = 0
        self.rowcount = rowcount
        self.executed: list[str] = []
        self.closed = False

    @property
    def description(self) -> Any:
        columns = self._sets[self._at][0]
        return [(name,) for name in columns] if columns else None

    def execute(self, sql: str) -> None:
        self.executed.append(sql)

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        return self._sets[self._at][1][:size]

    def close(self) -> None:
        self.closed = True


class _Advancing(_Cursor):
    """A cursor that steps through its sets, as a participating driver does."""

    def nextset(self) -> bool | None:
        if self._at + 1 >= len(self._sets):
            return None
        self._at += 1
        return True


class _Conn:
    # BigQuery uses the generic DBAPI cursor path under test here (SQL Server
    # executes for itself since #1688).
    provider = "bigquery"

    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def cursor(self) -> _Cursor:
        return self._cursor


def _executed(cursor: _Cursor) -> list[StatementResult]:
    return DBAdapter().execute_statements(_Conn(cursor), "any sql", limit=10)


class TestWhatComesBack:
    """A result per result, and a statement returning none is still an answer."""

    def test_rows_arrive_as_columns_and_mappings(self) -> None:
        results = _executed(_Cursor([(["id", "name"], [(1, "a"), (2, "b")])], rowcount=2))

        assert len(results) == 1
        assert results[0].columns == ["id", "name"]
        assert results[0].rows == [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]

    def test_a_statement_returning_nothing_is_not_a_failure(self) -> None:
        # What DDL and a call do. No description, so no columns -- an outcome,
        # not an error.
        results = _executed(_Cursor([([], [])], rowcount=-1))

        assert results[0].columns == []
        assert results[0].rows == []

    def test_the_answer_is_always_a_list(self) -> None:
        # Nothing above may assume there is exactly one, so even the single
        # case is a list rather than a result that happens to be alone.
        assert isinstance(_executed(_Cursor([([], [])])), list)

    def test_the_limit_bounds_one_result(self) -> None:
        rows = [(n,) for n in range(50)]
        results = _executed(_Cursor([(["n"], rows)]))

        assert len(results[0].rows) == 10

    def test_the_cursor_is_closed(self) -> None:
        cursor = _Cursor([([], [])])
        _executed(cursor)

        assert cursor.closed

    def test_a_failure_is_reported_as_one(self) -> None:
        class _Broken(_Cursor):
            def execute(self, sql: str) -> None:
                raise RuntimeError("the server refused")

        with pytest.raises(DatabaseError):
            _executed(_Broken([([], [])]))


class TestRowCount:
    """A count that is meaningful, or None. Never a driver's sentinel."""

    def test_a_real_count_crosses(self) -> None:
        assert _executed(_Cursor([([], [])], rowcount=7))[0].row_count == 7

    def test_unknown_becomes_none_rather_than_minus_one(self) -> None:
        # -1 is DBAPI's "unknown". It must not reach a reader as a number.
        assert _executed(_Cursor([([], [])], rowcount=-1))[0].row_count is None

    def test_a_driver_offering_no_count_at_all_is_none(self) -> None:
        cursor = _Cursor([([], [])])
        del cursor.rowcount

        assert _executed(cursor)[0].row_count is None


class TestTheTextIsNotRead:
    """Nothing counts statements, checks a keyword, or rewrites anything."""

    @pytest.mark.parametrize("sql", [
        "delete from t",
        "drop table t",
        "create or replace procedure p() as $$ begin x := 1; end $$",
        "call control.p_sweep()",
        "select * from t;",
        "select 1; select 2",
        "select 'a :b' as literal",
    ])
    def test_every_statement_reaches_the_driver_unaltered(self, sql: str) -> None:
        cursor = _Cursor([([], [])])
        DBAdapter().execute_statements(_Conn(cursor), sql, limit=10)

        assert cursor.executed == [sql]


class TestDispatch:
    """One result generically; several only where a provider claims them."""

    def test_a_cursor_that_cannot_advance_yields_one(self) -> None:
        # A DBAPI cursor without optional result-set advancement.
        assert len(_executed(_Cursor([(["a"], [(1,)])]))) == 1

    def test_a_cursor_that_will_not_advance_yields_one(self) -> None:
        class _Done(_Cursor):
            def nextset(self) -> None:
                return None

        assert len(_executed(_Done([(["a"], [(1,)])]))) == 1

    def test_every_set_the_cursor_exposes_is_read(self) -> None:
        # The defect this closes: the batch already ran, and everything past
        # the first set was discarded by us.
        cursor = _Advancing([
            (["a"], [(1,)]),
            (["b"], [(2,)]),
            (["c"], [(3,)]),
        ])

        results = _executed(cursor)

        assert [one.columns for one in results] == [["a"], ["b"], ["c"]]
        assert [one.rows for one in results] == [
            [{"a": 1}], [{"b": 2}], [{"c": 3}],
        ]

    def test_a_command_only_set_between_two_row_sets_is_kept(self) -> None:
        # A statement returning nothing is a result, not a gap: dropping it
        # would renumber every result after it.
        results = _executed(_Advancing([
            (["a"], [(1,)]), ([], []), (["c"], [(3,)]),
        ]))

        assert len(results) == 3
        assert results[1].columns == []

    def test_the_limit_applies_to_each_result_and_not_across_them(self) -> None:
        rows = [(n,) for n in range(50)]
        results = _executed(_Advancing([(["a"], rows), (["b"], rows)]))

        assert [len(one.rows) for one in results] == [10, 10]

    def test_a_failure_while_advancing_is_a_failure(self) -> None:
        # Not the end of the results. Swallowing it would report a truncated
        # batch as a complete one.
        class _Breaks(_Advancing):
            def nextset(self) -> bool:
                raise RuntimeError("the connection went away")

        with pytest.raises(DatabaseError):
            _executed(_Breaks([(["a"], [(1,)])]))

    def test_a_driver_that_never_finishes_is_not_followed_past_the_ceiling(
        self,
    ) -> None:
        # DBAPI says nextset answers true or None. One that answers true
        # forever would spin this loop inside a request thread; collection stops
        # at the ceiling and says it stopped (#1664) -- it is not reported as a
        # failed execution.
        from rey_lib.db.db_adapter import _MAX_RESULT_SETS

        class _Endless(_Cursor):
            def nextset(self) -> bool:
                return True

        results = _executed(_Endless([(["a"], [(1,)])]))

        assert len(results) == _MAX_RESULT_SETS
        assert results[-1].collection_truncated
        assert not any(one.collection_truncated for one in results[:-1])

    def test_exactly_the_ceiling_is_collected_whole(self) -> None:
        """#1664: the ceiling stops collection only when more results remain."""
        from rey_lib.db.db_adapter import _MAX_RESULT_SETS

        results = _executed(_Advancing([(["a"], [(n,)]) for n in range(_MAX_RESULT_SETS)]))

        assert len(results) == _MAX_RESULT_SETS
        assert not any(one.collection_truncated for one in results)

    def test_a_provider_that_claims_several_answers_with_several(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The multi-result contract, exercised where a provider declares it --
        # without the generic path claiming a capability it does not have.
        from rey_lib.db import db_adapter

        several = [
            StatementResult(columns=["a"], rows=[{"a": 1}], row_count=1),
            StatementResult(columns=["b"], rows=[{"b": 2}], row_count=1),
        ]

        class _Backend:
            @staticmethod
            def execute_statements(conn: Any, sql: str, *, params: dict, limit: int,
                                   result_mode: str, commit: bool,
                                   inserted_key: bool,
                                   batch_size: Any) -> list[StatementResult]:
                return several

        monkeypatch.setattr(db_adapter, "_backend", lambda provider: _Backend)

        assert _executed(_Cursor([([], [])])) == several


class TestThePostgresImplementation:
    """Its own, because arbitrary text cannot go through SQLAlchemy's text().

    Exercised against an in-memory database rather than the estate's: what is
    being proved is how the statement is handed to a driver, which is the same
    question whichever driver answers.
    """

    @staticmethod
    def _conn() -> Any:
        from sqlalchemy import create_engine
        return create_engine("sqlite://").connect()

    @staticmethod
    def _run(core: Any, sql: str) -> list[StatementResult]:
        from rey_lib.db import postgres_utils
        # core_connection hands the module the SQLAlchemy connection; here it
        # already is one.
        import rey_lib.db._sqlalchemy as sa
        original = sa.core_connection
        sa.core_connection = lambda conn: conn
        try:
            return postgres_utils.execute_statements(core, sql, limit=10)
        finally:
            sa.core_connection = original

    def test_a_colon_in_the_text_is_not_read_as_a_bind_parameter(self) -> None:
        # text() raises "A value is required for bind parameter 'b'" here. A
        # definition body or any literal with a colon would never reach the
        # database.
        core = self._conn()

        results = self._run(core, "SELECT 'a :b' AS x")

        assert results[0].rows == [{"x": "a :b"}]

    def test_a_statement_returning_nothing_answers_rather_than_raising(self) -> None:
        # keys() raises ResourceClosedError on such a result; returns_rows is
        # what is asked instead.
        core = self._conn()

        results = self._run(core, "CREATE TABLE t (id INTEGER)")

        assert results[0].columns == []
        assert results[0].rows == []

    def test_rows_come_back_as_columns_and_mappings(self) -> None:
        core = self._conn()
        self._run(core, "CREATE TABLE t (id INTEGER, name TEXT)")
        self._run(core, "INSERT INTO t VALUES (1, 'a'), (2, 'b')")

        results = self._run(core, "SELECT id, name FROM t ORDER BY id")

        assert results[0].columns == ["id", "name"]
        assert results[0].rows == [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]

    def test_the_limit_bounds_the_result(self) -> None:
        core = self._conn()
        self._run(core, "CREATE TABLE t (id INTEGER)")
        self._run(core, "INSERT INTO t SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3")

        results = self._run(core, "SELECT id FROM t")

        assert len(results[0].rows) <= 10

    def test_a_failure_is_reported_as_one(self) -> None:
        core = self._conn()

        with pytest.raises(DatabaseError):
            self._run(core, "SELECT * FROM nothing_here")

    def test_it_answers_with_a_list(self) -> None:
        # A list even for one, because Psycopg 3 exposes as many as the
        # execution produced and nothing above had to change to receive them.
        core = self._conn()

        assert isinstance(self._run(core, "SELECT 1 AS one"), list)


def _postgres(cursor: Any, monkeypatch: pytest.MonkeyPatch) -> list[StatementResult]:
    """Run the postgres provider against a cursor whose sets are known.

    A controlled cursor rather than a database: what is under test is the
    traversal, and proving it against a server would mean choosing statements
    to produce sets -- which is how a "proof row" gets written.
    """
    from rey_lib.db import _sqlalchemy, postgres_utils

    monkeypatch.setattr(
        _sqlalchemy, "raw_dbapi_connection",
        lambda conn: SimpleNamespace(cursor=lambda: cursor),
    )
    return postgres_utils.execute_statements(object(), "any sql", limit=10)


class TestPostgresTraversal:
    """Every set one execution exposes, which is what Psycopg 3 changed."""

    def test_two_sets_come_back_in_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        results = _postgres(
            _Advancing([(["a"], [(1,)]), (["b"], [(2,)])]), monkeypatch,
        )

        assert [one.columns for one in results] == [["a"], ["b"]]
        assert [one.rows for one in results] == [[{"a": 1}], [{"b": 2}]]

    def test_a_command_only_set_between_two_row_sets_is_kept(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The middle statement returns no rows -- a session command, not a
        # write. Dropping it would renumber every result after it.
        results = _postgres(
            _Advancing([(["a"], [(1,)]), ([], []), (["c"], [(3,)])]), monkeypatch,
        )

        assert len(results) == 3
        assert results[1].columns == []

    def test_one_statement_still_yields_one(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        assert len(_postgres(_Advancing([(["a"], [(1,)])]), monkeypatch)) == 1

    def test_the_limit_applies_to_each_set_and_not_across_them(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        rows = [(n,) for n in range(50)]
        results = _postgres(
            _Advancing([(["a"], rows), (["b"], rows)]), monkeypatch,
        )

        assert [len(one.rows) for one in results] == [10, 10]

    def test_a_failure_while_advancing_is_a_failure(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class _Breaks(_Advancing):
            def nextset(self) -> bool:
                raise RuntimeError("the connection went away")

        with pytest.raises(DatabaseError):
            _postgres(_Breaks([(["a"], [(1,)])]), monkeypatch)

    def test_results_beyond_the_ceiling_are_not_collected_and_that_is_stated(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1664: a collection bound, not a failed execution."""
        from rey_lib.db.postgres_utils import _MAX_RESULT_SETS

        results = _postgres(
            _Advancing([(["a"], [(n,)]) for n in range(_MAX_RESULT_SETS + 1)]), monkeypatch,
        )

        assert len(results) == _MAX_RESULT_SETS
        assert results[-1].collection_truncated
        assert not any(one.collection_truncated for one in results[:-1])

    def test_exactly_the_ceiling_is_collected_whole(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from rey_lib.db.postgres_utils import _MAX_RESULT_SETS

        results = _postgres(
            _Advancing([(["a"], [(n,)]) for n in range(_MAX_RESULT_SETS)]), monkeypatch,
        )

        assert len(results) == _MAX_RESULT_SETS
        assert not any(one.collection_truncated for one in results)

    def test_the_cursor_is_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cursor = _Advancing([(["a"], [(1,)])])
        _postgres(cursor, monkeypatch)

        assert cursor.closed


@pytest.mark.parametrize("wrapped", [False, True])
def test_postgres_full_diagnostic_is_for_results_not_persisted_evidence(monkeypatch, wrapped):
    """Keep PostgreSQL message, DETAIL, HINT and context without changing safe logs."""
    from rey_lib.errors.error_utils import build_safe_error_payload

    diagnostic = ("STOP: synthetic migration guard\nDETAIL: synthetic value TEST_ONLY_1780\n"
                  "HINT: use the existing owner connection\nCONTEXT: inline_code_block line 7 at RAISE")
    native = type("RaiseException", (Exception,), {})(diagnostic)
    native.sqlstate = "P0001"

    raised_by_driver = native
    if wrapped:
        raised_by_driver = RuntimeError("wrapper message must not replace PostgreSQL detail")
        raised_by_driver.orig = native

    class Broken(_Advancing):
        def execute(self, sql):
            raise raised_by_driver

    cursor = Broken([])
    with pytest.raises(DatabaseError) as raised:
        _postgres(cursor, monkeypatch)
    failure = raised.value
    assert failure.display_message == diagnostic
    assert str(failure) == "postgres_utils: execution failed: RaiseException; SQLSTATE P0001"
    assert "TEST_ONLY_1780" not in repr(build_safe_error_payload(failure))
    assert failure.__cause__ is None
    assert cursor.closed


class _Session:
    """A driver session with a transaction status, as Psycopg 3 reports it."""

    def __init__(self, cursor: "_Statements", status: str = "IDLE") -> None:
        import psycopg

        self._statuses = psycopg.pq.TransactionStatus
        self.info = SimpleNamespace(transaction_status=self._statuses[status])
        self._cursor = cursor
        cursor.session = self
        self.rolled_back = 0

    def cursor(self) -> "_Statements":
        return self._cursor

    def set(self, status: str) -> None:
        self.info.transaction_status = self._statuses[status]

    def rollback(self) -> None:
        self.rolled_back += 1
        self.set("IDLE")


class _Statements(_Advancing):
    """A cursor that moves its session's transaction status as PostgreSQL would."""

    session: _Session

    def __init__(self, sets: Any, fails: bool = False, leaves: str = "") -> None:
        super().__init__(sets)
        self.fails, self.leaves, self.advanced = fails, leaves, 0

    def execute(self, sql: str) -> None:
        super().execute(sql)
        if sql == "BEGIN":
            self.session.set("INTRANS")
        elif sql == "COMMIT":
            self.session.set("IDLE")
        elif self.fails:
            self.session.set("INERROR")
            raise RuntimeError("the text failed")
        elif self.leaves:
            self.session.set(self.leaves)

    def nextset(self) -> bool | None:
        self.advanced += 1
        return super().nextset()


def _postgres_session(session: _Session, monkeypatch: pytest.MonkeyPatch,
                      **options: Any) -> list[StatementResult]:
    """The postgres provider on a session whose transaction status is known (#656)."""
    from rey_lib.db import _sqlalchemy, postgres_utils

    monkeypatch.setattr(_sqlalchemy, "raw_dbapi_connection", lambda conn: session)
    return postgres_utils.execute_statements(object(), "the text", limit=10, **options)


class TestPostgresResultModeAndCommit:
    """no_return collects nothing; commit brackets the text in its own transaction (#656)."""

    def test_no_return_executes_once_and_traverses_nothing(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cursor = _Statements([(["a"], [(1,)]), (["b"], [(2,)])])

        assert _postgres_session(_Session(cursor), monkeypatch, result_mode="no_return") == []
        assert cursor.executed == ["the text"] and cursor.advanced == 0

    def test_commit_begins_runs_the_text_and_commits(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cursor = _Statements([([], [])])
        session = _Session(cursor)

        _postgres_session(session, monkeypatch, result_mode="no_return", commit=True)

        assert cursor.executed == ["BEGIN", "the text", "COMMIT"]
        assert session.info.transaction_status.name == "IDLE" and session.rolled_back == 0

    def test_a_transaction_the_text_ended_itself_is_not_committed_again(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cursor = _Statements([([], [])], leaves="IDLE")

        _postgres_session(_Session(cursor), monkeypatch, result_mode="no_return", commit=True)

        assert cursor.executed == ["BEGIN", "the text"]

    def test_a_failed_text_is_rolled_back_and_reported_sanitised(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cursor = _Statements([([], [])], fails=True)
        session = _Session(cursor)

        with pytest.raises(DatabaseError, match=r"execution failed: RuntimeError$"):
            _postgres_session(session, monkeypatch, result_mode="no_return", commit=True)
        assert cursor.executed == ["BEGIN", "the text"]
        assert session.rolled_back == 1 and cursor.closed

    def test_an_open_owned_transaction_is_rolled_back_when_collection_fails(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The text ran and the owned transaction is still open (INTRANS, not INERROR)
        when the failure comes: it is rolled back and never committed (#656)."""
        class _BreaksWhileCollecting(_Statements):
            def nextset(self) -> bool:
                raise RuntimeError("the connection went away")

        cursor = _BreaksWhileCollecting([(["a"], [(1,)]), (["b"], [(2,)])])
        session = _Session(cursor)

        with pytest.raises(DatabaseError, match=r"execution failed: RuntimeError$"):
            _postgres_session(session, monkeypatch, commit=True)
        assert cursor.executed == ["BEGIN", "the text"]  # no COMMIT
        assert session.rolled_back == 1
        assert session.info.transaction_status.name == "IDLE"

    @pytest.mark.parametrize("held", ["INTRANS", "INERROR"])
    def test_a_session_already_holding_a_transaction_is_refused_untouched(
        self, monkeypatch: pytest.MonkeyPatch, held: str,
    ) -> None:
        cursor = _Statements([([], [])])
        session = _Session(cursor, status=held)

        with pytest.raises(DatabaseError, match="already holds a transaction"):
            _postgres_session(session, monkeypatch, result_mode="no_return", commit=True)
        assert cursor.executed == [] and session.rolled_back == 0
        assert session.info.transaction_status.name == held

    def test_the_default_is_unchanged_no_begin_and_no_commit(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cursor = _Statements([(["a"], [(1,)])])

        assert len(_postgres_session(_Session(cursor), monkeypatch)) == 1
        assert cursor.executed == ["the text"]


class TestTheGenericPathDeclinesWhatItCannotDo:
    """A provider without its own execution declines result_mode and commit (#656)."""

    @pytest.mark.parametrize("options", [{"result_mode": "no_return"}, {"commit": True}])
    def test_declined_before_anything_runs(self, options: dict[str, Any]) -> None:
        from rey_lib.errors.error_utils import UnsupportedDatabaseCapabilityError

        cursor = _Advancing([(["a"], [(1,)])])
        with pytest.raises(UnsupportedDatabaseCapabilityError, match="does not execute with"):
            DBAdapter().execute_statements(_Conn(cursor), "any sql", limit=10, **options)
        assert cursor.executed == []


class _BoundCursor:
    """A driver cursor answering one result, recording each statement and its values."""

    def __init__(self, rows: list[tuple[Any, ...]], columns: list[str]) -> None:
        self.rows = rows
        self.description = [(name,) for name in columns] if columns else None
        self.rowcount = -1
        self.executed: list[tuple[str, Any]] = []
        self.closed = False

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))

    def fetchone(self) -> Any:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self.rows)

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        return self.rows[:size]

    def nextset(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


def _bound(monkeypatch: pytest.MonkeyPatch, cursor: _BoundCursor, sql: str,
           params: dict[str, Any], **options: Any) -> list[StatementResult]:
    """The PostgreSQL provider binding on the psycopg dialect, over a known cursor."""
    from sqlalchemy.dialects.postgresql import psycopg as dialect

    from rey_lib.db import _sqlalchemy, postgres_utils

    monkeypatch.setattr(_sqlalchemy, "raw_dbapi_connection",
                        lambda conn: SimpleNamespace(cursor=lambda: cursor))
    monkeypatch.setattr(_sqlalchemy, "core_connection",
                        lambda conn: SimpleNamespace(dialect=dialect.dialect()))
    return postgres_utils.execute_statements(object(), sql, params=params, **options)


class TestPostgresBinding:
    """#1683: named parameters bound on the one cursor path, as execute_named_sql bound them."""

    def test_named_binds_become_the_drivers_and_values_travel_separately(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cursor = _BoundCursor([(42,)], ["f"])

        results = _bound(monkeypatch, cursor, "SELECT f(:run_id, :name)",
                         {"run_id": "R", "name": "N"}, limit=None, result_mode="scalar_result")

        assert cursor.executed == [("SELECT f(%(run_id)s, %(name)s)",
                                    {"run_id": "R", "name": "N"})]
        assert results[0].rows == [{"f": 42}]

    def test_type_casts_are_not_binds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cursor = _BoundCursor([("1",)], ["x"])

        _bound(monkeypatch, cursor, "SELECT (:x)::text", {"x": "1"}, limit=None,
               result_mode="scalar_result")

        assert cursor.executed[0][0] == "SELECT (%(x)s)::text"

    def test_a_percent_sign_is_escaped_only_where_values_are_bound(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cursor = _BoundCursor([("5%",)], ["p"])

        _bound(monkeypatch, cursor, "SELECT '5%', :a", {"a": 1}, limit=1)

        assert cursor.executed[0][0] == "SELECT '5%%', %(a)s"

    def test_a_bind_without_a_value_is_refused_before_anything_runs(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cursor = _BoundCursor([], [])

        with pytest.raises(DatabaseError, match=r"no value was given for bind\(s\) \['b'\]"):
            _bound(monkeypatch, cursor, "SELECT :a, :b", {"a": 1}, limit=1)
        assert cursor.executed == []

    @pytest.mark.parametrize("rows, columns, refusal", [
        ([], ["f"], "none was returned"),
        ([(1, 2)], ["a", "b"], "one value"),
    ])
    def test_scalar_result_keeps_its_checks(
        self, monkeypatch: pytest.MonkeyPatch, rows: list, columns: list, refusal: str,
    ) -> None:
        with pytest.raises(DatabaseError, match=refusal):
            _bound(monkeypatch, _BoundCursor(rows, columns), "SELECT :a", {"a": 1},
                   limit=None, result_mode="scalar_result")

    def test_every_row_where_no_limit_is_given(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cursor = _BoundCursor([(1,), (2,), (3,)], ["id"])

        results = _bound(monkeypatch, cursor, "SELECT :b", {"b": 1}, limit=None)

        assert results[0].rows == [{"id": 1}, {"id": 2}, {"id": 3}]

    def test_a_mapping_is_adapted_as_this_provider_binds_it(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The values pass through _adapt_parameters, as execute_named_sql passed them."""
        cursor = _BoundCursor([], [])

        _bound(monkeypatch, cursor, "SELECT :doc", {"doc": {"a": 1}}, result_mode="no_return",
               limit=None)

        assert cursor.executed[0][1] == {"doc": '{"a": 1}'}


class TestTheDriver:
    """The connector this provider now speaks through."""

    def test_psycopg_three_is_what_is_installed(self) -> None:
        import psycopg

        assert psycopg.__version__.startswith("3.")

    def test_the_url_names_the_psycopg_dialect(self) -> None:
        # Read from the URL rather than by connecting: which driver is spoken
        # is settled before any server is involved.
        from sqlalchemy.engine.url import make_url

        assert make_url("postgresql+psycopg://u:p@h/db").get_dialect().driver == "psycopg"

    def test_the_provider_map_answers_for_the_new_module(self) -> None:
        from rey_lib.db.db_adapter import _MODULE_PREFIXES

        assert _MODULE_PREFIXES["psycopg"] == "postgres"


class TestJsonbAdaptation:
    """What the driver is handed for each parameter, and why.

    Unit, and deliberately nothing stored: the question is what leaves this
    module, which is answerable without a database.
    """

    def test_a_mapping_is_handed_over_as_json_text(self) -> None:
        from rey_lib.db.postgres_utils import _adapt_parameters

        assert _adapt_parameters({"doc": {"a": 1}}) == {"doc": '{"a": 1}'}

    def test_a_list_is_handed_over_as_json_text(self) -> None:
        # The case Psycopg 3 would otherwise adapt as a PostgreSQL *array*.
        # It never sees a list, because this serialises first.
        from rey_lib.db.postgres_utils import _adapt_parameters

        assert _adapt_parameters({"doc": [1, 2]}) == {"doc": "[1, 2]"}

    def test_a_float_is_handed_over_as_a_decimal(self) -> None:
        # PostgreSQL resolves a routine call using IMPLICIT casts only, and
        # float8 -> numeric is an ASSIGNMENT cast. A numeric parameter given a
        # float makes the routine unresolvable -- "procedure ... does not
        # exist", naming types that look perfectly reasonable.
        from decimal import Decimal

        from rey_lib.db.postgres_utils import _adapt_parameters

        assert _adapt_parameters({"n": 1.5}) == {"n": Decimal("1.5")}

    def test_a_float_carries_no_binary_representation_error(self) -> None:
        # Decimal(0.1) is 0.1000000000000000055511151231257827, which would be
        # stored. str() first, so what lands is what the profiler measured.
        from decimal import Decimal

        from rey_lib.db.postgres_utils import _adapt_parameters

        assert _adapt_parameters({"n": 0.1}) == {"n": Decimal("0.1")}

    def test_a_non_finite_float_is_left_alone(self) -> None:
        # NaN and infinity are not what the rule is for, and converting them
        # would decide a question about numeric's own limits nobody asked.
        import math

        from rey_lib.db.postgres_utils import _adapt_parameters

        assert math.isnan(_adapt_parameters({"n": float("nan")})["n"])

    def test_everything_else_is_untouched(self) -> None:
        from rey_lib.db.postgres_utils import _adapt_parameters

        # bool included deliberately: it is not a float subclass, and adapting
        # it would be a silent type change on every boolean parameter.
        assert _adapt_parameters({"n": 1, "s": "x", "none": None, "b": True}) == {
            "n": 1, "s": "x", "none": None, "b": True,
        }
