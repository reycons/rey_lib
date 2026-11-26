"""A load that begins at a database rather than a file.

    QuerySource -> IdentityTransform -> DatabaseObjectIdentity

THE ARCHITECTURAL PROOF, and the construction site around it. No CLI and no
surface: what is asserted is that a source data object with NO FILE PRIMITIVE
passes through the same ``_load_one_file`` every file load uses, that its rows
reach the destination, and that ``load_query_to_table`` is a way in for a
caller holding two connection names and a statement.

Both halves already existed and could not meet. ``QuerySource`` (824d33f) is
the database family's read side; the boundary (757915f) stopped flattening
its source into a path. This is the first load that needs both.

The source reads a REAL engine rather than a substitute. A double answering
``read_validated`` would prove the boundary calls it, which was never in
doubt; what is worth proving is that a statement's own result -- columns and
rows the database produced -- survives the whole operation.
"""

from __future__ import annotations

from tests.support.batched_execution import built_rows

from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.data.data_transform import IdentityTransform
from rey_lib.data.errors import DataStructureError
from rey_lib.db.database_objects import DatabaseObjectIdentity
from rey_lib.db.query_source import QuerySource
from rey_lib.load import load_operation
from tests.support.connector_double import ConnectorPrimitives
from tests.support.table_primitive import stand_beneath_the_table

#: Where these loads write. A table that already exists: creating one from a
#: non-row source is its own open question and is not this test's business.
_TARGET = DatabaseObjectIdentity(
    connection="warehouse", catalog="", schema="landing", name="records",
)


class _Destination(ConnectorPrimitives):
    """The WRITE adapter, recording what the load hands it.

    **It has no ``query_rows`` deliberately.** The source reads through
    DatabaseQuery over the source connection (backlog 757) and the destination
    is written through DatabaseTable over the target's -- and giving this one a
    read method would assert a sharing that the contract does not have. The
    source reads a real DuckDB, because the point is that a real result set
    crosses the boundary.
    """

    def __init__(self, columns: list[str]) -> None:
        self.columns = columns
        self.inserted: list[dict[str, Any]] = []
        self.insert_columns: list[str] = []

    def supports_provider_capability(self, _conn, _capability) -> bool:
        """No native path. A statement is not a file a provider can read."""
        return False

    def has_table(self, *_args, **_kwargs) -> bool:
        return True

    def get_table_columns(self, *_args, **_kwargs) -> list[str]:
        return list(self.columns)

    def bulk_insert(self, _conn, _schema, _table, rows, columns) -> int:
        self.inserted.extend(rows)
        self.insert_columns = list(columns)
        return built_rows(rows)

    def is_truncation_error(self, _exc) -> bool:
        return False

    def record_create(self, *_args, **_kwargs) -> bool:
        raise AssertionError("the destination exists; nothing may create it")



@pytest.fixture()
def engine():
    """One in-memory DuckDB holding the source relation."""
    from rey_lib.db.duckdb_utils import open_memory_connection

    with open_memory_connection() as conn:
        conn.execute("CREATE TABLE orders (a INTEGER, b VARCHAR)")
        conn.execute("INSERT INTO orders VALUES (1, 'x'), (2, 'y'), (3, 'z')")
        yield conn


def _load(monkeypatch, run_log, source: Any, destination: _Destination,
          transform: Any = None) -> int:
    """Run one load through the shared boundary and return the rows loaded."""
    stand_beneath_the_table(monkeypatch, destination)
    monkeypatch.setattr(
        load_operation, "shared_connection",
        lambda _ctx, _name: SimpleNamespace(
            handle=lambda: SimpleNamespace(
                commit=lambda: None, rollback=lambda: None,
            )
        ),
    )
    # Nothing is routed, and this proves the source is why rather than the
    # policy: a movement IS declared, and a source with no path has nothing
    # to move.
    monkeypatch.setattr(
        load_operation, "execute_movements",
        lambda *_a, **_k: pytest.fail("a database source has nothing to route"),
    )

    return load_operation._load_one_file(
        source,
        # None, so the boundary builds the IdentityTransform itself -- the
        # same construction a direct file load goes through.
        transform,
        _TARGET,
        ctx=SimpleNamespace(), run_log=run_log,
        transform_cfg=None,
        load_cfg=SimpleNamespace(
            name="a_database_load",
            load=SimpleNamespace(destination_table="landing.records"),
            movements=SimpleNamespace(success=["archive"], failure=["reject"]),
        ),
        paths=SimpleNamespace(),
    )


def _source(engine, statement: str = "SELECT a, b FROM orders ORDER BY a"):
    return QuerySource(engine, statement)


class TestADatabaseSourceCrossesTheBoundary:
    """The blocker is gone, or it is not."""

    def test_its_rows_reach_the_destination(
        self, engine, monkeypatch, run_log
    ) -> None:
        """THE PROOF. A source with no file primitive loads.

        Before 757915f this raised on the boundary's first line, reaching
        neither the transform nor the target.
        """
        destination = _Destination(["a", "b"])

        loaded = _load(monkeypatch, run_log, _source(engine), destination)

        assert loaded == 3
        assert destination.inserted == [
            {"a": 1, "b": "x"}, {"a": 2, "b": "y"}, {"a": 3, "b": "z"},
        ]

    def test_the_insert_is_built_from_the_querys_own_columns(
        self, engine, monkeypatch, run_log
    ) -> None:
        """In order, because that is what the insert is built from."""
        destination = _Destination(["a", "b"])

        _load(monkeypatch, run_log, _source(engine), destination)

        assert destination.insert_columns == ["a", "b"]

    def test_a_column_the_transform_adds_is_compared_not_the_querys(
        self, engine, monkeypatch, run_log
    ) -> None:
        """#1323: a Transform stamping a column the query does not select loads
        into a table that has it -- the comparison is the Transform's output."""

        class _Stamping(IdentityTransform):
            def transform(self, records):
                return [{"file_mutation_id": 7, **record} for record in records]

        destination = _Destination(["file_mutation_id", "a", "b"])

        loaded = _load(monkeypatch, run_log, _source(engine), destination, _Stamping())

        assert loaded == 3
        assert destination.insert_columns == ["file_mutation_id", "a", "b"]

    def test_a_statement_selecting_fewer_columns_is_loaded(
        self, engine, monkeypatch, run_log
    ) -> None:
        """#1323: what is checked is the Transform's output against the
        destination -- every produced column is one the table has. Destination
        columns the output does not produce are not this check."""
        destination = _Destination(["a", "b"])

        loaded = _load(
            monkeypatch, run_log,
            _source(engine, "SELECT a FROM orders"), destination,
        )

        assert loaded == 3
        assert destination.insert_columns == ["a"]

    def test_an_empty_result_is_refused_as_an_empty_file_is(
        self, engine, monkeypatch, run_log
    ) -> None:
        destination = _Destination(["a", "b"])

        loaded = _load(
            monkeypatch, run_log,
            _source(engine, "SELECT a, b FROM orders WHERE a < 0"), destination,
        )

        assert loaded == 0
        assert destination.inserted == []

    def test_it_never_takes_the_file_native_path(
        self, engine, monkeypatch, run_log
    ) -> None:
        """``load_from_path`` needs a path, and this source has none.

        The gate refuses it before that call rather than raising inside it --
        which is the failure this would have been, had the source claimed to
        declare its structure.
        """
        destination = _Destination(["a", "b"])
        monkeypatch.setattr(
            load_operation._DataLoader, "load_from_path",
            lambda *_a, **_k: pytest.fail("a statement is not a path"),
        )

        assert _load(monkeypatch, run_log, _source(engine), destination) == 3


class TestWhatItRecords:
    """Evidence for a source that has no path to record."""

    def test_it_names_the_source_and_records_no_path(
        self, engine, monkeypatch, run_log
    ) -> None:
        """ABSENT, not empty.

        A blank ``path`` reads as a delivery whose location was lost; a
        database source never had one.
        """
        records: list[dict] = []
        monkeypatch.setattr(
            load_operation, "log_row_count",
            lambda _run_log, **kwargs: records.append(kwargs),
        )

        _load(monkeypatch, run_log, _source(engine), _Destination(["a", "b"]))

        assert "path" not in records[0]
        assert records[0]["subject"].startswith("QuerySource(")
        assert records[0]["count"] == 3
        assert records[0]["schema"] == "landing"
        assert records[0]["table"] == "records"


class TestTheConstructionSite:
    """``load_query_to_table`` -- the public way in.

    The boundary above is reached directly by the tests that prove it. This
    is what a caller actually has: two configured connection NAMES, a
    statement and a destination.
    """

    @staticmethod
    def _call(monkeypatch, engine, run_log, destination: _Destination, **over):
        """Run the entry point, recording which connections it asked for."""
        asked: list[str] = []

        def _shared(_ctx, name: str):
            asked.append(name)
            return SimpleNamespace(handle=lambda: engine)

        # ONLY the write adapter. The read adapter is left real, because
        # that is the one the source is given -- substituting both would hide
        # which role each is playing.
        stand_beneath_the_table(monkeypatch, destination)
        monkeypatch.setattr(load_operation, "shared_connection", _shared)
        from rey_lib.load import source as source_module
        monkeypatch.setattr(source_module, "shared_connection", _shared)
        monkeypatch.setattr(
            load_operation, "execute_movements",
            lambda *_a, **_k: pytest.fail("a query load has nothing to route"),
        )

        arguments = {
            "statement": "SELECT a, b FROM orders ORDER BY a",
            "source_connection": "warehouse_read",
            "destination": "landing.records",
            "connection": "warehouse",
            **over,
        }
        loaded = load_operation.load_query_to_table(
            SimpleNamespace(), run_log, **arguments
        )
        return loaded, asked

    def test_it_loads_what_the_statement_returns(
        self, engine, monkeypatch, run_log
    ) -> None:
        destination = _Destination(["a", "b"])

        loaded, _asked = self._call(monkeypatch, engine, run_log, destination)

        assert loaded == 3
        assert destination.inserted == [
            {"a": 1, "b": "x"}, {"a": 2, "b": "y"}, {"a": 3, "b": "z"},
        ]

    def test_each_end_names_its_own_connection(
        self, engine, monkeypatch, run_log
    ) -> None:
        """TWO NAMES, AND THEY MAY DIFFER.

        The source is opened here because a source must be readable before
        there is anything to transfer; the target's is opened inside the
        boundary from target.connection, where a database is first needed.
        Both are configured NAMES resolved through the one registry.
        """
        _loaded, asked = self._call(
            monkeypatch, engine, run_log, _Destination(["a", "b"]))

        assert asked == ["warehouse_read", "warehouse"]

    def test_it_does_not_go_through_the_file_feed(
        self, engine, monkeypatch, run_log
    ) -> None:
        """ConfiguredLoad picks files up; a query has nothing to discover.

        Passing a statement through it would mean calling a query a
        one-element file list, which is the flattening the boundary stopped
        doing.
        """
        monkeypatch.setattr(
            load_operation, "_ConfiguredLoad",
            lambda *_a, **_k: pytest.fail("a query is not a file feed"),
        )

        loaded, _asked = self._call(
            monkeypatch, engine, run_log, _Destination(["a", "b"]))

        assert loaded == 3

    def test_a_destination_lacking_a_produced_column_is_refused(
        self, engine, monkeypatch, run_log
    ) -> None:
        """#1323: the Transform's output is compared with the destination."""
        destination = _Destination(["a"])

        loaded, _asked = self._call(monkeypatch, engine, run_log, destination)

        assert loaded == 0
        assert destination.inserted == []
