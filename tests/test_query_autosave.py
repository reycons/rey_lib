"""Workbench retention uses existing owners and the mapped Control procedure.

The store below is isolated fixture state. These tests never write the live DB.
"""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.control.control import Control
from rey_lib.db.database_query import DatabaseQuery
from rey_lib.errors.error_utils import ConfigError, DatabaseError
from rey_lib.load import Source
from rey_lib.load import source as source_module


class SavedQueries:
    def __init__(self) -> None:
        self.rows: dict[int, dict[str, Any]] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.failure: DatabaseError | None = None
        self.signed_in_calls: list[bool] = []

    def get_saved_query(self, saved_query_id: int) -> dict[str, Any] | None:
        row = self.rows.get(saved_query_id)
        return dict(row) if row is not None else None

    def save_query(self, saved_query_id: int | None, name: str,
                   sql_statement: str, sql_dialect: str, **metadata: Any) -> dict[str, Any]:
        self.calls.append((saved_query_id, name, sql_statement, sql_dialect))
        self.signed_in_calls.append(metadata.pop("signed_in", False))
        if self.failure is not None:
            raise self.failure
        identity = saved_query_id or len(self.rows) + 1
        row = {**self.rows.get(identity, {"saved_query_id": identity, "name": name}),
               "sql_statement": sql_statement, "sql_dialect": sql_dialect, **metadata}
        self.rows[identity] = row
        return dict(row)


def test_edits_do_not_save_until_the_owner_save_operation_is_called() -> None:
    store = SavedQueries()
    query = DatabaseQuery("SELECT 1")

    assert query.save(store) == 1
    query.update(statement="SELECT 2")
    assert len(store.calls) == 1
    assert store.rows[1]["sql_statement"] == "SELECT 1"
    assert query.projection()["navigation"]["modified"] is True
    query.save(store)

    assert len(store.rows) == 1
    assert store.calls[-1] == (1, "Adhoc query", "SELECT 2", "sql")
    assert query.projection()["saved_query_id"] == 1
    assert query.projection()["navigation"] == {
        "modified": False, "can_close": True, "label": "Adhoc query"}
    assert "result" not in query.projection()


def test_blank_draft_waits_for_text_and_clearing_keeps_the_last_saved_text() -> None:
    store = SavedQueries()
    query = DatabaseQuery("")
    assert query.save(store) is None
    assert store.calls == []
    query.update(statement="SELECT 1")
    assert store.calls == []
    query.save(store)
    query.update(statement="  ")
    assert store.rows[1]["sql_statement"] == "SELECT 1"
    assert query.projection()["statement"] == "  "
    assert query.projection()["navigation"]["modified"] is True


def test_internal_queries_never_gain_persistence_from_construction_or_update() -> None:
    query = DatabaseQuery("SELECT :value", {"value": 10})
    query.update(statement="SELECT 2")
    assert "saved_query_id" not in query.projection()
    assert query.projection()["navigation"]["modified"] is True


def test_repeated_edits_and_simultaneous_save_requests_do_not_create_copies() -> None:
    store = SavedQueries()
    query = DatabaseQuery("SELECT 1")
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(lambda _: query.save(store), range(8))) == [1] * 8
    query.update(statement="SELECT 1", current_page=2)
    assert len(store.calls) == 1
    assert len(store.rows) == 1
    other = DatabaseQuery("SELECT 1")
    assert other.save(store) == 2


def test_execution_connection_is_not_persisted_and_dialect_is_metadata() -> None:
    store = SavedQueries()
    query = DatabaseQuery("SELECT 1", connection=SimpleNamespace(name="first", provider="duckdb"))
    query.save(store)
    query.update(connection=SimpleNamespace(name="second", provider="postgres"))
    assert store.calls == [(None, "Adhoc query", "SELECT 1", "duckdb")]
    assert set(store.rows[1]) == {"saved_query_id", "name", "sql_statement", "sql_dialect"}
    assert query.connection.name == "second"


def test_save_failure_keeps_the_edit_and_saved_identity_and_can_retry() -> None:
    store = SavedQueries()
    query = DatabaseQuery("SELECT 1")
    query.save(store)
    store.failure = DatabaseError("Save refused")
    query.update(statement="SELECT 2")
    with pytest.raises(DatabaseError, match="Save refused"):
        query.save(store)
    assert query.statement == "SELECT 2"
    assert query.projection()["saved_query_id"] == 1
    assert query.projection()["navigation"]["modified"] is True
    assert query.projection()["save_error"] == "Save refused"
    assert store.rows[1]["sql_statement"] == "SELECT 1"
    store.failure = None
    query.save(store)
    assert len(store.rows) == 1
    assert query.projection()["save_error"] is None
    assert query.projection()["navigation"]["modified"] is False


def test_failed_first_save_is_not_projected_as_a_saved_initial_statement() -> None:
    store = SavedQueries()
    store.failure = DatabaseError("Save refused")
    query = DatabaseQuery("SELECT 1")
    with pytest.raises(DatabaseError):
        query.save(store)
    assert query.projection()["saved_query_id"] is None
    assert query.projection()["navigation"]["modified"] is True


def test_clearing_a_never_saved_draft_leaves_no_pending_write_or_stale_error() -> None:
    store = SavedQueries()
    store.failure = DatabaseError("Save refused")
    query = DatabaseQuery("SELECT 1")
    with pytest.raises(DatabaseError):
        query.save(store)
    query.update(statement="")
    query.save(store)
    assert query.projection()["saved_query_id"] is None
    assert query.projection()["save_error"] is None
    assert query.projection()["navigation"]["modified"] is False


def test_reverting_to_the_persisted_statement_clears_a_prior_save_failure() -> None:
    store = SavedQueries()
    query = DatabaseQuery("SELECT 1")
    query.save(store)
    store.failure = DatabaseError("Save refused")
    query.update(statement="SELECT 2")
    with pytest.raises(DatabaseError):
        query.save(store)
    query.update(statement="SELECT 1")
    query.save(store)
    assert query.projection()["save_error"] is None
    assert query.projection()["navigation"]["modified"] is False


def test_source_retains_its_own_saved_identity_and_raw_template(monkeypatch: pytest.MonkeyPatch) -> None:
    store = SavedQueries()
    monkeypatch.setattr(source_module, "_control_of", lambda ctx, purpose: store)
    monkeypatch.setattr(source_module, "shared_connection",
                        lambda ctx, name: SimpleNamespace(name=name, provider="duckdb"))
    source = Source({"statement": "SELECT * FROM '{file_path}'", "source-connection": "data",
                     "file": "/example/orders.csv"}, selected="database")
    source.observe_governed_context({"transform_query_id": 10})
    monkeypatch.setattr(source, "save_query", lambda ctx: pytest.fail("No transform-template write"))
    ctx = SimpleNamespace()
    assert source.save(ctx) == 1
    assert store.rows[1]["sql_statement"] == "SELECT * FROM '{file_path}'"
    source.update("statement", "SELECT count(*) FROM '{file_path}'")
    assert len(store.calls) == 1
    assert source.query_projection()["navigation"]["modified"] is True
    source.save(ctx)
    first = source.query(ctx)
    with pytest.raises(source_module.ConfigError, match="outstanding execution"):
        source.query(ctx)
    assert "saved_query_id" not in first.projection()
    assert source.query_projection()["saved_query_id"] == 1
    assert source.query_projection()["navigation"]["modified"] is False
    assert len(store.rows) == 1
    assert source.value("statement") == "SELECT count(*) FROM '{file_path}'"


def test_source_selection_and_edits_never_save_automatically(monkeypatch: pytest.MonkeyPatch) -> None:
    store = SavedQueries()
    monkeypatch.setattr(source_module, "_control_of", lambda ctx, purpose: store)
    source = Source({"statement": "SELECT 1"}, selected="file")
    source.update("statement", "SELECT 2")
    assert store.calls == []
    assert source.save(SimpleNamespace()) is None
    assert store.calls == []
    source.select("database")
    assert store.calls == []
    source.save(SimpleNamespace())
    assert store.rows[1]["sql_statement"] == "SELECT 2"


def test_source_failed_save_keeps_its_edited_template_and_projects_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    store = SavedQueries()
    monkeypatch.setattr(source_module, "_control_of", lambda ctx, purpose: store)
    source = Source({"statement": "SELECT 1"}, selected="database")
    source.save(SimpleNamespace())
    store.failure = DatabaseError("Save refused")
    source.update("statement", "SELECT 2")
    with pytest.raises(DatabaseError):
        source.save(SimpleNamespace())
    assert source.value("statement") == "SELECT 2"
    assert source.query_projection()["save_error"] == "Save refused"
    assert source.query_projection()["navigation"]["modified"] is True
    assert store.rows[1]["sql_statement"] == "SELECT 1"


def test_control_uses_its_existing_signed_in_map_call_and_stored_result(monkeypatch) -> None:
    control = Control.__new__(Control)
    control._ctx = object()
    user_connection = object()
    monkeypatch.setattr("rey_lib.control.control.connection_owner", lambda: SimpleNamespace(
        configuration_connection=lambda ctx: user_connection))
    calls = []
    stored = {"saved_query_id": 42, "sql_statement": "SELECT 1", "sql_dialect": "sql"}

    def call(connection: Any, action: str, values: dict, key: str) -> dict:
        calls.append((connection, action, values, key))
        return dict(stored)

    control._signed_in_stored = call
    assert control.save_query(None, "Query", "SELECT 1", "sql") == stored
    assert calls == [(user_connection, "save_query", {"saved_query_id": None, "name": "Query",
                                   "sql_statement": "SELECT 1", "sql_dialect": "sql",
                                   "saved_query_collection_id": None, "description": None,
                                   "plan": None, "backlog_ids": None, "applied": None}, "saved_query_id")]


@pytest.mark.parametrize("row", [None, {},
    {"saved_query_id": 1, "sql_statement": "wrong", "sql_dialect": "sql"},
    {"saved_query_id": 2, "sql_statement": "SELECT 1", "sql_dialect": "sql"},
])
def test_control_refuses_a_missing_or_mismatched_stored_row(row: Any, monkeypatch) -> None:
    control = Control.__new__(Control)
    control._ctx = object()
    monkeypatch.setattr("rey_lib.control.control.connection_owner", lambda: SimpleNamespace(
        configuration_connection=lambda ctx: object()))
    control._signed_in_stored = lambda *args, **kwargs: row
    with pytest.raises(ConfigError, match="stored row"):
        control.save_query(1, "Query", "SELECT 1", "sql")


def test_saved_definition_opens_clean_and_edits_keep_its_identity_and_classification() -> None:
    store = SavedQueries()
    store.rows[42] = {
        "saved_query_id": 42, "saved_query_collection_id": 18,
        "name": "Customer query", "description": "Customers with orders",
        "sql_statement": "SELECT * FROM customers", "sql_dialect": "postgres",
        "installation_id": 7, "collection_name": "Reporting",
        "owner_login": "query_owner", "visibility": "private",
    }
    query = DatabaseQuery.from_saved(store, 42)
    assert query.save(store) == 42  # an unchanged explicit Save is a no-op
    assert store.calls == []
    assert query.connection is None and query.params == {}
    shown = query.projection()
    assert shown["statement"] == store.rows[42]["sql_statement"]
    assert "result" not in shown
    assert shown["settings"] == {
        "name": "Customer query", "description": "Customers with orders",
        "sql_dialect": "postgres", "saved_query_collection_id": 18,
        "collection_name": "Reporting", "owner_login": "query_owner", "visibility": "private",
        "visibility_options": [{"value": "private", "label": "Private"},
                               {"value": "shared", "label": "Shared"}],
        "plan": None, "backlog_ids": [], "applied": None,
    }
    assert shown["navigation"] == {"modified": False, "can_close": True, "label": "Customer query"}
    query.update(connection=SimpleNamespace(name="another", provider="duckdb"))
    assert store.calls == []
    query.update(statement="SELECT id FROM customers")
    assert store.calls == []
    assert query.projection()["navigation"]["modified"] is True
    query.save(store)
    assert store.calls == [(42, "Customer query", "SELECT id FROM customers", "postgres")]
    assert list(store.rows) == [42]
    assert store.rows[42]["saved_query_collection_id"] == 18
    assert query.projection()["settings"]["collection_name"] == "Reporting"


@pytest.mark.parametrize("identity", [0, -1, "42", True])
def test_saved_query_refuses_an_invalid_identity_before_reading(identity: Any) -> None:
    with pytest.raises(DatabaseError, match="positive saved_query_id"):
        DatabaseQuery.from_saved(object(), identity)


def test_inaccessible_saved_definition_is_not_replaced_with_a_blank_or_adhoc_query() -> None:
    store = SavedQueries()
    with pytest.raises(DatabaseError, match="unavailable"):
        DatabaseQuery.from_saved(store, 42)
    assert store.rows == {} and store.calls == []


def test_control_reads_by_id_through_its_existing_signed_in_row_map(monkeypatch) -> None:
    control = Control.__new__(Control)
    control._ctx = object()
    user_connection = object()
    monkeypatch.setattr("rey_lib.control.control.connection_owner", lambda: SimpleNamespace(
        configuration_connection=lambda ctx: user_connection))
    calls = []
    row = {"saved_query_id": 42}
    control._call_rows = lambda *a, **kw: pytest.fail("No service read")
    control._signed_in_rows = lambda connection, action, values: (
        calls.append((connection, action, values)) or [row])
    assert control.get_saved_query(42) == row
    assert calls == [(user_connection, "get_saved_query", {"saved_query_id": 42})]
    control._signed_in_rows = lambda *a, **kw: []
    assert control.get_saved_query(42) is None


def test_sql_tracking_collection_and_optional_links_save_without_changing_sql() -> None:
    store = SavedQueries()
    sql = "-- purpose\nSELECT 'unchanged';\n"
    query = DatabaseQuery(sql)
    query.update(description="Purpose only", plan="2026-11-28: reviewed, not applied",
                 saved_query_collection_id=19, backlog_ids=[1757, 1742, 1757])
    query.save(store)
    assert store.rows[1]["sql_statement"] == sql
    assert store.rows[1]["description"] == "Purpose only"
    assert store.rows[1]["plan"] == "2026-11-28: reviewed, not applied"
    assert store.rows[1]["backlog_ids"] == [1742, 1757]
    query.update(plan=query.plan + "\nOwner verification outstanding")
    assert query.projection()["navigation"]["modified"] is True
    query.save(store)
    assert len(store.rows) == 1 and len(store.calls) == 2
    assert query.projection()["settings"]["plan"].endswith("verification outstanding")
    query.save(store)
    assert len(store.calls) == 2
    assert query.selection == "" and query.statement == sql


def test_global_saved_sql_opens_unbound_with_tracking_and_keeps_its_identity() -> None:
    store = SavedQueries()
    store.rows[7] = {"saved_query_id": 7, "name": "historical.applied",
                     "sql_statement": "\\set ON_ERROR_STOP on\nSELECT 1;\n", "sql_dialect": "postgres",
                     "saved_query_collection_id": 50, "installation_id": None,
                     "description": "Documented purpose", "plan": "Application unknown",
                     "backlog_ids": [1757], "owner_login": "llm_developer", "visibility": "shared"}
    query = DatabaseQuery.from_saved(store, 7)
    assert query.connection is None
    assert query.plan == "Application unknown" and query.backlog_ids == [1757]
    query.save(store)
    assert store.calls == []
    query.update(statement=query.statement + "-- an explicit edit\n", selection="SELECT 1")
    query.save(store)
    assert query.saved_query_id == 7
    assert store.rows[7]["sql_statement"] == query.statement
    assert store.rows[7]["plan"] == "Application unknown"
    assert query.selection == "SELECT 1"
    assert store.signed_in_calls == [True]


@pytest.mark.parametrize("changes", [{"backlog_ids": [True]}, {"backlog_ids": [0]},
    {"saved_query_collection_id": False}, {"saved_query_collection_id": -1}, {"plan": {}},
    {"description": []}])
def test_invalid_repository_metadata_is_refused_before_working_state_changes(changes: dict) -> None:
    query = DatabaseQuery("SELECT 1")
    with pytest.raises(DatabaseError):
        query.update(statement="changed", **changes)
    assert query.statement == "SELECT 1"


def test_source_saved_identity_belongs_to_its_retained_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    store = SavedQueries()
    monkeypatch.setattr(source_module, "_control_of", lambda ctx, purpose: store)
    monkeypatch.setattr(source_module, "shared_connection",
                        lambda ctx, name: SimpleNamespace(name=name, provider="duckdb"))
    source = Source({"statement": "SELECT '{file_path}'", "source-connection": "data",
                     "file": "example.csv"}, selected="database")
    held = source.sql
    held.update(plan="A Source draft", saved_query_collection_id=20)
    source.save(SimpleNamespace())
    assert source.sql is held and held.saved_query_id == 1
    assert "_saved_query_id" not in vars(source)
    execution = source.query(SimpleNamespace())
    assert execution.saved_query_id == held.saved_query_id
    assert execution.statement == "SELECT 'example.csv'"
    assert held.statement == "SELECT '{file_path}'"
    assert store.rows[1]["plan"] == "A Source draft"


def test_control_does_not_acknowledge_dropped_tracking_metadata(monkeypatch) -> None:
    control = Control.__new__(Control)
    control._ctx = object()
    monkeypatch.setattr("rey_lib.control.control.connection_owner", lambda: SimpleNamespace(
        configuration_connection=lambda ctx: object()))
    control._signed_in_stored = lambda *args, **kwargs: {
        "saved_query_id": 1, "sql_statement": "SELECT 1", "sql_dialect": "sql", "plan": "old"}
    with pytest.raises(ConfigError, match="plan"):
        control.save_query(1, "Query", "SELECT 1", "sql", plan="new")


def test_existing_name_argument_does_not_turn_unchanged_sql_into_an_extra_save() -> None:
    store = SavedQueries()
    query = DatabaseQuery("SELECT 1")
    query.save(store)
    query.save(store, name="Reading label")
    assert len(store.calls) == 1
    assert store.rows[1]["name"] == "Adhoc query"


def test_repository_metadata_retains_its_existing_noncomparing_nonrepr_contract() -> None:
    plain = DatabaseQuery("SELECT 1")
    saved = DatabaseQuery("SELECT 1", saved_query_id=77, plan="private tracking",
                          description="purpose", saved_query_collection_id=5, backlog_ids=[1757])
    assert plain == saved
    assert "private tracking" not in repr(saved)


@pytest.mark.parametrize("saved_query_id", [None, 77])
@pytest.mark.parametrize("signed_in", [False, True])
def test_persistence_uses_existing_user_connection_not_execution_or_service(
        monkeypatch, saved_query_id, signed_in) -> None:
    from rey_lib.control import control as module
    user_connection = object()
    ctx = object()
    looked_up = []
    owner = SimpleNamespace(configuration_connection=lambda supplied: looked_up.append(supplied) or user_connection)
    monkeypatch.setattr(module, "connection_owner", lambda: owner)
    control = Control.__new__(Control)
    control._ctx = ctx
    control._call = lambda *a, **kw: pytest.fail("Global writes cannot use the service Control connection")
    calls = []
    stored = {"saved_query_id": 77, "sql_statement": "SELECT 1", "sql_dialect": "postgres"}
    control._signed_in_stored = lambda connection, action, values, key: calls.append(
        (connection, action, values, key)) or stored
    assert control.save_query(saved_query_id, "Query", "SELECT 1", "postgres", signed_in=signed_in) == stored
    assert looked_up == [ctx]
    assert calls[0][0] is user_connection and calls[0][1] == "save_query"
    assert calls[0][3] == "saved_query_id"
    assert calls[0][2]["plan"] is None  # no context-derived tracking override


@pytest.mark.parametrize("signed_in", [False, True])
def test_persistence_refuses_an_absent_user_connection_without_fallback(monkeypatch, signed_in) -> None:
    from rey_lib.control import control as module
    monkeypatch.setattr(module, "connection_owner", lambda: SimpleNamespace(configuration_connection=lambda ctx: None))
    control = Control.__new__(Control)
    control._ctx = object()
    control._call = lambda *a, **kw: pytest.fail("No saved-credential fallback")
    with pytest.raises(ConfigError, match="signed-in owner's"):
        control.save_query(77, "Query", "SELECT 1", "postgres", signed_in=signed_in)


def test_saved_query_read_refuses_an_absent_user_connection_without_fallback(monkeypatch) -> None:
    monkeypatch.setattr("rey_lib.control.control.connection_owner", lambda: SimpleNamespace(
        configuration_connection=lambda ctx: None))
    control = Control.__new__(Control)
    control._ctx = object()
    control._call_rows = lambda *a, **kw: pytest.fail("No service read")
    with pytest.raises(ConfigError, match="signed-in owner's"):
        control.get_saved_query(77)


def test_first_save_and_update_keep_execution_separate_from_user_persistence(monkeypatch) -> None:
    user_connection, execution_connection = object(), SimpleNamespace(provider="postgres")
    monkeypatch.setattr("rey_lib.control.control.connection_owner", lambda: SimpleNamespace(
        configuration_connection=lambda ctx: user_connection))
    control = Control.__new__(Control)
    control._ctx = object()
    control._call = lambda *a, **kw: pytest.fail("No service save")
    calls = []

    def stored(connection, action, values, key):
        calls.append((connection, action, dict(values)))
        return {**values, "saved_query_id": 77, "installation_id": 7}

    control._signed_in_stored = stored
    query = DatabaseQuery("select 'test' as test", connection=execution_connection)
    assert query.save(control) == 77
    query.update(statement="select 'changed' as test")
    assert query.save(control) == 77
    assert query.connection is execution_connection
    assert [call[0] for call in calls] == [user_connection, user_connection]
    assert [call[2]["saved_query_id"] for call in calls] == [None, 77]
    assert calls[1][2]["sql_statement"] == "select 'changed' as test"


def test_new_explicit_global_save_can_use_the_same_user_owned_path() -> None:
    store = SavedQueries()
    query = DatabaseQuery("SELECT 1", saved_query_collection_id=19)
    query.save(store, signed_in=True)
    assert store.signed_in_calls == [True]
    assert "signed_in" not in store.rows[1]


def test_explicit_user_owned_save_keeps_its_existing_persistence_context_on_later_runs() -> None:
    store = SavedQueries()
    query = DatabaseQuery("SELECT 1", saved_query_collection_id=19)
    query.save(store, signed_in=True)
    query.update(statement="SELECT 2")
    query.save(store)
    assert store.signed_in_calls == [True, True]


def test_source_projects_its_canonical_sql_saved_state_when_sql_is_saved_directly() -> None:
    store = SavedQueries()
    source = Source({"statement": "SELECT 1"}, selected="database")
    source.sql.update(plan="SQL-owned tracking")
    source.sql.save(store)
    reading = source.query_projection()
    assert reading["saved_query_id"] == source.sql.saved_query_id == 1
    assert reading["settings"]["plan"] == "SQL-owned tracking"
    assert reading["navigation"]["modified"] is False
