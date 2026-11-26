"""The adapter refuses by name for a contract its provider cannot answer.

No database is opened. What is asserted is the DISPATCH: that every method the
adapter fulfils by calling a same-named provider function checks support first,
so a provider that does not implement one produces a stated refusal instead of
an AttributeError raised from inside the call.

That distinction is the whole point. The adapter was publishing a contract its
providers do not uniformly satisfy and had no way to notice: PostgreSQL was
missing five of the ten direct-dispatch methods, and the first one the loader
touches failed as an attribute error before any of its own logic ran.
"""

from __future__ import annotations

from typing import Any

import pytest

from rey_lib.db import db_adapter as adapter_module
from rey_lib.db.db_adapter import DBAdapter, _PROVIDER_CONTRACT_CAPABILITIES
from rey_lib.errors.error_utils import (
    ConfigError,
    UnsupportedDatabaseCapabilityError,
)


class _Backend:
    """A provider module exposing only the names it is given.

    Records what was called: the dispatch tests are about whether the provider
    function was REACHED, not what it returned. Some adapter methods normalise
    their provider's answer, so a return value is not a reliable witness that
    the call happened.
    """

    def __init__(self, *implemented: str) -> None:
        self.calls: list[str] = []
        for name in implemented:
            setattr(self, name, self._recorder(name))

    def _recorder(self, name: str):
        def _call(*_args, **_kwargs):
            self.calls.append(name)
            # A structure read is ordered by the adapter, so it is answered in
            # its shape (backlog 725); anything else, with a marker.
            return {} if name == "schema_metadata" else "answered"
        return _call


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> DBAdapter:
    """An adapter whose provider inference is fixed, so only dispatch is tested."""
    instance = DBAdapter()
    monkeypatch.setattr(
        DBAdapter, "_provider_for_conn", lambda _self, _conn: "postgres"
    )
    return instance


def _with_backend(monkeypatch: pytest.MonkeyPatch, backend: Any) -> None:
    """Replace the module lookup, leaving the real provider modules alone."""
    monkeypatch.setattr(adapter_module, "_backend", lambda _provider: backend)


# Every declared capability, with the ADAPTER CALL that reaches it and
# arguments that satisfy its signature. Kept as data so a capability added to
# the contract without a dispatch to match shows up here rather than going
# unexercised. Most are reached by the adapter method of the same name; the two
# primitives are reached through the adapter operations built from them.
_CALLS: dict[str, tuple[str, tuple]] = {
    "get_table_columns": ("get_table_columns", ("schema", "table")),
    "bulk_insert": ("bulk_insert", ("schema", "table", [], ["a"])),
    # One-row and targeted table DML (backlog database.table_dml_surface).
    "insert": ("insert", ("schema", "table", {"a": 1})),
    "update": ("update", ("schema", "table", {"a": 1}, {"b": 2})),
    "delete": ("delete", ("schema", "table", {"b": 2})),
    # Optional for a provider, but dispatched exactly like the rest -- a
    # caller that did not ask for support first must still get a named
    # refusal rather than an AttributeError from inside the call.
    "insert_from_path": ("insert_from_path", ("schema", "table", "/tmp/source.csv", ["a"])),
    # THE PRIMITIVES DatabaseTable's `drop` and `delete_all_rows` are written
    # from (backlog 722). A provider missing either cannot empty or drop a
    # destination, and the load must be told which primitive is missing, by name.
    "quote_identifier": ("quote_identifier", ("name",)),
    # How a statement names one relation, where its provider writes its own (1365).
    "relation_reference": ("relation_reference", ("catalog", "schema", "name")),
    "execute_statement": ("execute_statement", ("DELETE FROM t",)),
    # What a catalog says about one table, for DatabaseTable.read_ddl (backlog 695).
    "table_column_catalog": ("table_column_catalog", ("schema", "table")),
    "table_native_definition": ("table_native_definition", ("schema", "table")),
    # Existence and view-definition facts, for DatabaseTable.exists and
    # DatabaseView.read_ddl (backlog 698).
    "table_exists": ("table_exists", ("catalog", "schema", "table")),
    "view_native_definition": ("view_native_definition", ("schema", "view")),
    # The schema's structure facts, for DatabaseSchema.read (backlog 725).
    "schema_metadata": ("get_schema_metadata", ("schema",)),
    # A routine's stored source, for DatabaseProcedure.read_ddl (backlog 695).
    "get_routine_definition": (
        "routine_native_definition", ("schema", "name", "", "procedure"),
    ),
    # What a catalog says about one index, for DatabaseIndex.read_ddl (backlog 695).
    "index_column_catalog": ("index_column_catalog", ("schema", "table", "index")),
    "index_native_definition": ("index_native_definition", ("schema", "table", "index")),
    # What a catalog says about one constraint, for the key and constraint
    # objects' read_ddl (backlog 695).
    "constraint_catalog": ("constraint_catalog", ("schema", "table", "name")),
    "constraint_native_definition": (
        "constraint_native_definition", ("schema", "table", "name"),
    ),
    # A trigger's stored definition, for DatabaseTrigger.read_ddl (backlog 695).
    "trigger_native_definition": ("trigger_native_definition", ("schema", "table", "name")),
    # What a catalog says about one sequence, for DatabaseSequence.read_ddl (695).
    "sequence_catalog": ("sequence_catalog", ("schema", "name")),
    "sequence_native_definition": ("sequence_native_definition", ("schema", "name")),
    # What a catalog says about one user-defined type, for
    # DatabaseUserDefinedType.read_ddl (backlog 695).
    "user_type_catalog": ("user_type_catalog", ("schema", "name")),
    # The inventory the database objects claim their entries from
    # (DatabaseObjectListing, backlog 723).
    "list_database_objects": ("list_database_objects", ()),
}


def _reach(adapter: DBAdapter, capability: str) -> Any:
    """Make the adapter call that reaches one capability."""
    method, arguments = _CALLS[capability]
    return getattr(adapter, method)(object(), *arguments)


class TestNoUnsupportedCombinationReachesAttributeLookup:
    """The contract-level acceptance, asserted for every declared capability."""

    def test_the_declared_set_and_the_exercised_set_are_the_same(self) -> None:
        """So a capability cannot be declared and then never dispatched."""
        assert set(_CALLS) == set(_PROVIDER_CONTRACT_CAPABILITIES)

    @pytest.mark.parametrize("capability", sorted(_CALLS))
    def test_a_provider_missing_it_refuses_by_name(
        self, adapter: DBAdapter, monkeypatch: pytest.MonkeyPatch, capability: str
    ) -> None:
        """Naming BOTH the provider and the capability is what makes it actionable.

        An AttributeError names the attribute and leaves the reader to work out
        which provider was in play and whether the name was a typo or a gap.
        """
        # Everything BUT this one, so the refusal can only be about it.
        _with_backend(monkeypatch, _Backend(*(set(_CALLS) - {capability})))

        with pytest.raises(UnsupportedDatabaseCapabilityError) as raised:
            _reach(adapter, capability)

        assert "postgres" in str(raised.value)
        assert capability in str(raised.value)

    @pytest.mark.parametrize("capability", sorted(_CALLS))
    def test_the_refusal_is_not_an_attribute_error(
        self, adapter: DBAdapter, monkeypatch: pytest.MonkeyPatch, capability: str
    ) -> None:
        """The defect this closes, stated as its own assertion.

        UnsupportedDatabaseCapabilityError is not an AttributeError subclass,
        so this fails if any dispatch is ever returned to bare attribute
        access -- which is exactly the change that would look harmless.
        """
        _with_backend(monkeypatch, _Backend(*(set(_CALLS) - {capability})))

        with pytest.raises(Exception) as raised:
            _reach(adapter, capability)

        assert not isinstance(raised.value, AttributeError)

    @pytest.mark.parametrize("capability", sorted(_CALLS))
    def test_a_provider_implementing_it_is_called(
        self, adapter: DBAdapter, monkeypatch: pytest.MonkeyPatch, capability: str
    ) -> None:
        """The check gates the call; it does not replace it."""
        backend = _Backend(*_CALLS)
        _with_backend(monkeypatch, backend)

        _reach(adapter, capability)

        assert capability in backend.calls


class TestSupportIsResolvedNotListed:
    """Why there is no second table of which provider implements what."""

    def test_support_follows_the_module(
        self, adapter: DBAdapter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A hand-kept list would drift from the modules it describes.

        That drift IS this defect one level up: a declaration asserting a
        capability the provider does not have would refuse nothing, and one
        asserting a gap that had since been filled would refuse a capability
        that works.
        """
        _with_backend(monkeypatch, _Backend())
        assert adapter.supports_provider_capability(object(), "bulk_insert") is False

        _with_backend(monkeypatch, _Backend("bulk_insert"))
        assert adapter.supports_provider_capability(object(), "bulk_insert") is True

    def test_a_provider_whose_driver_is_absent_answers_false(
        self, adapter: DBAdapter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An absent driver is "this installation cannot", never a raise (backlog 326)."""
        def absent(_provider: str) -> Any:
            raise ModuleNotFoundError("No module named 'pyodbc'")

        monkeypatch.setattr(adapter_module, "_backend", absent)

        assert adapter.supports_provider_capability(object(), "bulk_insert") is False

    def test_a_backend_that_fails_otherwise_still_raises(
        self, adapter: DBAdapter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only an ImportError is an absence; anything else is a fault."""
        def broken(_provider: str) -> Any:
            raise RuntimeError("backend failed while importing")

        monkeypatch.setattr(adapter_module, "_backend", broken)

        with pytest.raises(RuntimeError):
            adapter.supports_provider_capability(object(), "bulk_insert")

    def test_an_unknown_capability_raises_rather_than_answering_false(
        self, adapter: DBAdapter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A typo must not read as "unsupported".

        Answering False would make a misspelled capability indistinguishable
        from a real gap, and the refusal message would then name a capability
        that does not exist. This mirrors supports() for metadata.
        """
        _with_backend(monkeypatch, _Backend())

        with pytest.raises(ConfigError) as raised:
            adapter.supports_provider_capability(object(), "get_table_colunms")

        assert "get_table_colunms" in str(raised.value)

    def test_the_retired_stored_procedure_calls_are_gone(self) -> None:
        """#1681 S3: call_proc and call_proc_with_output had no callers and are retired.

        Routines are called through DatabaseProcedure / DatabaseFunction; nothing
        offers the positional stored-procedure calls any more.
        """
        from rey_lib.db import (
            bigquery_utils, duckdb_utils, mysql_utils, postgres_utils, sqlserver_utils,
        )

        for capability in ("call_proc", "call_proc_with_output"):
            assert not hasattr(DBAdapter, capability)
            assert capability not in adapter_module._PROVIDER_CONTRACT_CAPABILITIES
            for provider in (bigquery_utils, duckdb_utils, mysql_utils, postgres_utils,
                             sqlserver_utils):
                assert not hasattr(provider, capability), provider.__name__

    def test_the_postgres_load_path_is_complete(self) -> None:
        """What a load reaches the provider for, now that the table owns its DDL.

        The loader reads columns and inserts through the adapter; DatabaseTable
        reaches the provider only through the primitives (backlog 690).
        """
        from rey_lib.db import postgres_utils

        for capability in (
            "get_table_columns",
            "bulk_insert",
            "quote_identifier",
            "execute_statement",
            "fetch_rows",
        ):
            assert hasattr(postgres_utils, capability)

    def test_table_semantics_are_not_a_provider_capability(self) -> None:
        """Existence and creation are DatabaseTable's, not the connector's (backlog 690).

        A provider answers primitives -- the existence FACT is one (backlog
        698), asked through DatabaseTable.exists -- and the table decides what
        "exists" means and how it is created.
        """
        from rey_lib.db import postgres_utils

        assert "create_staging_table_if_not_exists" not in _PROVIDER_CONTRACT_CAPABILITIES
        assert not hasattr(postgres_utils, "create_staging_table_if_not_exists")


class TestEveryProviderHasThePrimitives:
    """Required, not optional: a gap fails here rather than in a load."""

    @pytest.mark.parametrize("provider", ["postgres", "mysql", "duckdb", "sqlserver"])
    @pytest.mark.parametrize("primitive", [
        "quote_identifier", "execute_statement", "fetch_rows",
        # Table DML (backlog database.table_dml_surface): every provider in this slice.
        "insert", "update", "delete",
    ])
    def test_the_provider_module_defines_it(self, provider: str, primitive: str) -> None:
        """Read from the module source, so an absent driver cannot hide a gap."""
        import ast
        from pathlib import Path

        import rey_lib.db as db_package

        source = Path(db_package.__file__).parent / f"{provider}_utils.py"
        defined = {
            node.name for node in ast.parse(source.read_text()).body
            if isinstance(node, ast.FunctionDef)
        }
        assert primitive in defined

    def test_no_provider_writes_the_table_statements_itself(self) -> None:
        """DELETE FROM and DROP TABLE are the adapter's, written once."""
        from pathlib import Path

        import rey_lib.db as db_package

        for provider in ("postgres", "mysql", "duckdb", "sqlserver"):
            text = (Path(db_package.__file__).parent / f"{provider}_utils.py").read_text()
            assert "def delete_all_rows" not in text, provider
            assert "def drop_table" not in text, provider


class TestWhatIsDeliberatelyOutsideTheRegistry:
    """One method looks like it belongs and does not."""

    def test_is_truncation_error_is_not_a_declared_capability(self) -> None:
        """It takes no connection, so there is no provider to refuse for.

        It asks every registered backend in turn and swallows the ones that
        cannot answer, so a missing implementation is already absorbed. Adding
        it to the registry would require a provider the signature does not
        carry.
        """
        assert "is_truncation_error" not in _PROVIDER_CONTRACT_CAPABILITIES
