"""What the relational destination sends, and what it never sends.

No database is opened. These assert the boundary the schema declares: staging
is filled, one procedure is called, and nothing touches storage -- which is the
whole reason the writer can hold no privilege on it.
"""

from __future__ import annotations

from tests.support.batched_execution import built_rows

from typing import Any

import pytest

from rey_lib.errors.error_utils import DatabaseError, StateError
from rey_lib.repository_map.code_index import CodeIndexWriter, IndexedRepository
from rey_lib.repository_map import code_index_database as module
from rey_lib.repository_map.code_index_database import CodeIndexDatabaseWriter

#: The run's batch step the promotion records its own step beneath (#270).
_PARENT = 41

#: The one promotion, as the recording map below writes it (#541): through the code
#: procedure map, by its binding, never a CALL assembled in Python -- carrying the
#: parent step (#270).
_PUBLISHED = "MAP code.publish_code_index [('batch_step_id', 41), ('scan', True)]"


@pytest.fixture(autouse=True)
def routed(monkeypatch):
    """Route the writer's map resolution and calls to a recorder: each call is written
    into the statements of the connection it was made on, in order."""
    class _ProcedureMap:
        def __init__(self, map_name, action):
            self.map_name, self.action = map_name, action

        @classmethod
        def resolve(cls, _conn, _map_cfg, map_name, action):
            return cls(map_name, action)

        def call(self, conn, values, _run_log, run_ctx=None):
            conn.statements.append(f"MAP {self.map_name}.{self.action} {sorted(values.items())}")
            return {"outputs": {}, "rows": None}

    monkeypatch.setattr(module, "ProcedureMap", _ProcedureMap)
    monkeypatch.setattr(module, "get_procedure_map", lambda _ctx, name: object())


class _Adapter:
    """An adapter that records instead of connecting."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.inserts: list[tuple[str, str, int, list[str]]] = []

    def execute_sql(
        self,
        _conn: Any,
        sql_text: str,
        _named_params: dict[str, Any],
        _result_mode: str,
    ) -> None:
        self.statements.append(sql_text)

    def quote_identifier(self, _conn: Any, name: str) -> str:
        return f'"{name}"'

    def execute_statements(self, conn: Any, sql_text: str, *, params: dict, limit: Any,
                           result_mode: str, commit: bool, offset: Any, order_by: Any,
                           filters: Any, read_only: bool, inserted_key: bool,
                           batch_size: Any) -> list:
        """DatabaseQuery.run's dispatch (#1686): the statement, its count as one result."""
        from rey_lib.db.database_query import StatementResult

        if batch_size is not None:
            return []  # a bulk insert's batch (#1688): executed, nothing collected
        return [StatementResult(columns=[], rows=[], row_count=self._statement(conn, sql_text))]

    def _statement(self, _conn: Any, sql_text: str) -> int:
        """Where DatabaseTable.delete_all_rows sends its statement."""
        self.statements.append(sql_text)
        return 0

    def bulk_insert(
        self,
        _conn: Any,
        schema: str,
        table: str,
        rows: list[dict[str, Any]],
        columns: list[str],
    ) -> int:
        self.inserts.append((schema, table, len(rows), columns))
        return built_rows(rows)


def _indexed() -> list[IndexedRepository]:
    return [
        IndexedRepository(
            repository="data_engine",
            header={
                "repository_key": "data_engine",
                "revision": "abc123",
                "branch": "main",
                "working_tree_status": "clean",
                "content_hash": "c" * 64,
                "generator_version": "1.0.0",
                "rules_hash": "r" * 64,
            },
            files=[
                {
                    "relative_path": "db.py",
                    "language": "Python",
                    "content_hash": "f" * 64,
                    "is_generated": False,
                    "is_vendor": False,
                    "is_test": False,
                    "symbols": [
                        {
                            "symbol_kind": "function",
                            "name": "connect",
                            "qualified_name": "connect",
                            "owner": "",
                            "is_public": True,
                            "start_line": 10,
                            "start_column": 0,
                            "end_line": 18,
                            "dotted_identity": "db.connect",
                        }
                    ],
                }
            ],
            edges=[
                {
                    "relative_path": "db.py",
                    "source_line": 12,
                    "source_column": 4,
                    "from_id": "file:db.py",
                    "to_reference": "psycopg.connect",
                    "edge_kind": "call",
                    "evidence": "ast.Call",
                }
            ],
        )
    ]


class TestTheWriteBoundary:
    """Staging and one call, and nothing else."""

    def test_it_satisfies_the_writer_contract(self) -> None:
        assert isinstance(CodeIndexDatabaseWriter(_Adapter(), None, object()), CodeIndexWriter)

    def test_storage_is_never_written_to_directly(self) -> None:
        """The writer holds no privilege on storage; it must not try to use one."""
        adapter = _Adapter()
        CodeIndexDatabaseWriter(adapter, adapter, object()).replace_index(_indexed(), _PARENT)

        staged = {table for _schema, table, _count, _columns in adapter.inserts}
        assert staged <= {
            "repository_stage", "file_stage", "symbol_stage", "edge_stage",
        }

        # Every statement either empties staging or calls a procedure. A
        # storage table named anywhere would mean the writer needs a privilege
        # the schema does not give it.
        for statement in adapter.statements:
            if statement.startswith("MAP"):
                continue
            assert statement.startswith('DELETE FROM "code_stage".')
            assert statement.endswith('_stage"')

    def test_the_replacement_is_one_call(self) -> None:
        """Atomicity is the schema's, so exactly one promotion is issued."""
        adapter = _Adapter()
        CodeIndexDatabaseWriter(adapter, adapter, object()).replace_index(_indexed(), _PARENT)

        calls = [s for s in adapter.statements if s.startswith("MAP")]
        assert calls == [_PUBLISHED]
        # Never a CALL assembled in Python (#541).
        assert not [s for s in adapter.statements if s.startswith("CALL")]

    def test_it_promotes_the_scan_and_never_the_architecture(self) -> None:
        """Facts only (backlog 639): nothing authored is staged beside the scan."""
        adapter = _Adapter()
        CodeIndexDatabaseWriter(adapter, adapter, object()).replace_index(_indexed(), _PARENT)

        assert _PUBLISHED in adapter.statements
        staged = {table for _schema, table, _count, _columns in adapter.inserts}
        assert "concept_stage" not in staged
        assert "realization_stage" not in staged

    def test_staging_is_emptied_before_it_is_filled(self) -> None:
        """A previous run that staged and failed to promote must not survive.

        Otherwise the next promotion would publish a mixture of two scans.
        """
        adapter = _Adapter()
        CodeIndexDatabaseWriter(adapter, adapter, object()).replace_index(_indexed(), _PARENT)

        deletes = [s for s in adapter.statements if s.startswith("DELETE")]
        assert deletes == [
            'DELETE FROM "code_stage"."control_flow_edge_stage"',
            'DELETE FROM "code_stage"."control_flow_node_stage"',
            'DELETE FROM "code_stage"."control_flow_coverage_stage"',
            'DELETE FROM "code_stage"."reference_evidence_stage"',
            'DELETE FROM "code_stage"."definition_evidence_stage"',
            'DELETE FROM "code_stage"."semantic_coverage_stage"',
            'DELETE FROM "code_stage"."call_argument_stage"',
            'DELETE FROM "code_stage"."raise_site_stage"',
            'DELETE FROM "code_stage"."return_site_stage"',
            'DELETE FROM "code_stage"."class_attribute_stage"',
            'DELETE FROM "code_stage"."access_stage"',
            'DELETE FROM "code_stage"."assignment_stage"',
            'DELETE FROM "code_stage"."parameter_stage"',
            'DELETE FROM "code_stage"."edge_stage"',
            'DELETE FROM "code_stage"."symbol_stage"',
            'DELETE FROM "code_stage"."file_stage"',
            'DELETE FROM "code_stage"."repository_stage"',
        ]

    def test_a_symbol_carries_the_keys_that_resolve_it(self) -> None:
        """Staging holds natural keys; storage identity is minted by the schema.

        Named rather than pattern-matched. ``from_id`` is a scanned fact -- the
        record id of the file an edge was written in -- and ends in ``_id``
        without being identity the schema mints. What must never be staged is
        a surrogate, because a caller that supplies one is choosing storage
        identity for itself.
        """
        adapter = _Adapter()
        CodeIndexDatabaseWriter(adapter, adapter, object()).replace_index(_indexed(), _PARENT)

        minted = {
            "repository_id", "code_file_id", "code_symbol_id", "code_edge_id",
            "concept_id", "parent_concept_id", "realization_id",
        }
        columns = {table: cols for _s, table, _c, cols in adapter.inserts}
        assert columns["symbol_stage"][:2] == ["repository_key", "relative_path"]
        assert columns["edge_stage"][:2] == ["repository_key", "relative_path"]
        for staged in columns.values():
            assert not minted.intersection(staged)


class TestTheParentStep:
    """Each routine records its own step beneath the run's (#270)."""

    def test_a_publication_without_a_parent_is_refused_before_staging(self) -> None:
        """No parent, no publication: nothing is emptied, staged or called."""
        adapter = _Adapter()

        with pytest.raises(StateError):
            CodeIndexDatabaseWriter(adapter, adapter, object()).replace_index(_indexed(), None)

        assert adapter.statements == []
        assert adapter.inserts == []

    def test_clear_passes_the_parent(self) -> None:
        """The administrative clear takes the parent like every other publisher."""
        adapter = _Adapter()
        CodeIndexDatabaseWriter(adapter, adapter, object()).clear(_PARENT)

        assert adapter.statements == ["MAP code.clear_code_index [('batch_step_id', 41)]"]

    def test_clear_without_a_parent_is_refused(self) -> None:
        """No parent is invented for an administrative clear."""
        adapter = _Adapter()

        with pytest.raises(StateError):
            CodeIndexDatabaseWriter(adapter, adapter, object()).clear(None)

        assert adapter.statements == []


class _FailingAdapter(_Adapter):
    """An adapter whose staging load fails on one named table."""

    def __init__(self, fails_on: str) -> None:
        super().__init__()
        self._fails_on = fails_on

    def bulk_insert(
        self,
        conn: Any,
        schema: str,
        table: str,
        rows: list[dict[str, Any]],
        columns: list[str],
    ) -> int:
        if table == self._fails_on:
            raise DatabaseError(f"bulk_insert failed for {schema}.{table}")
        return super().bulk_insert(conn, schema, table, rows, columns)


class TestPublicationIsAllOrNothing:
    """A staged load that fails must leave the published index untouched."""

    @pytest.mark.parametrize(
        "fails_on", ["repository_stage", "file_stage", "symbol_stage"]
    )
    def test_a_failed_staging_load_never_publishes(self, fails_on: str) -> None:
        """The promotion is the publication boundary and must not be reached.

        Staging itself is not authoritative -- a half-filled staging table
        means nothing -- so the failure surfaces and the live index is exactly
        what it was before the run.
        """
        adapter = _FailingAdapter(fails_on)

        with pytest.raises(DatabaseError):
            CodeIndexDatabaseWriter(adapter, adapter, object()).replace_index(_indexed(), _PARENT)

        assert not [s for s in adapter.statements if s.startswith("MAP")]

    def test_every_staging_set_is_loaded_before_the_call(self) -> None:
        """All three, in dependency order, and the call comes last."""
        adapter = _Adapter()
        CodeIndexDatabaseWriter(adapter, adapter, object()).replace_index(_indexed(), _PARENT)

        assert [table for _s, table, _c, _cols in adapter.inserts] == [
            "repository_stage",
            "file_stage",
            "symbol_stage",
            "edge_stage",
        ]
        assert adapter.statements[-1] == _PUBLISHED
