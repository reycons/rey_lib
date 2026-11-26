"""The Map creates, validates and retains its mapped objects and their state (#1488).

One mapped object per canonical identity within a Map, whatever it is drawn as;
the complete identity validated before it is held; live structure where the live
listing holds the object, the indexed reference where the index alone does --
absence from evidence, never from an error; each object's state its own, the
focus lists' order and names exactly as given.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.db.database_objects import (
    DatabaseColumn, DatabaseFunction, DatabaseObjectIdentity, DatabaseParameter,
    DatabaseRoutineIdentity, DatabaseSchema, DatabaseTable, DatabaseView,
)
from rey_lib.errors.error_utils import AppError, DatabaseError
from rey_lib.inferred_architecture import object_map as module
from rey_lib.inferred_architecture.map_objects import (
    MapClass, MapCodeFunction, MapColumn, MapDatabaseMember, MapFunction,
    MapIndexedDatabaseObject, MapIndexObject, MapParameter, MapTable, MapViewObject,
)
from rey_lib.repository_map.indexed_database_object import IndexedDatabaseObject
from rey_lib.inferred_architecture.object_map import SCHEMA_PROJECTION, ObjectMap
from rey_lib.repository_map.index_object import CODE_SYMBOL, IndexIdentity
from tests.test_object_map import _schema
from tests.test_table_map_context import _published


def _db(node_id: str, schema: str, name: str, object_type: str, *, kind: str = "table",
        signature: str = "", depth: int = 1) -> dict[str, Any]:
    """A database node as the table-context read draws it."""
    return {"id": node_id, "kind": kind, "label": f"{schema}.{name}", "depth": depth,
            "identity": {"schema": schema, "name": name, "object_type": object_type,
                         "signature": signature}}


def _symbol(symbol_id: int, kind: str) -> dict[str, Any]:
    """A Python node as the table-context read draws it."""
    return {"id": f"symbol:{symbol_id}", "kind": "code", "label": f"pkg.n{symbol_id}",
            "depth": 1, "identity": {"code_symbol_id": symbol_id, "object_type": kind,
                                     "name": f"mod.n{symbol_id}",
                                     "dotted_identity": f"pkg.mod.n{symbol_id}",
                                     "repository_key": "rey", "relative_path": "pkg/mod.py",
                                     "start_line": 1}}


def _mapped(*nodes: dict[str, Any], published: dict[int, Any] | None = None) -> ObjectMap:
    """The control schema's map, focused on table ``run`` with ``nodes`` around it."""
    rows = [{"root_count": 1, "root_id": "db:1",
             "nodes": [_db("db:1", "control", "run", "table", depth=0), *nodes], "edges": []}]
    symbols = published if published is not None else {
        node["identity"]["code_symbol_id"]: _published(node) for node in nodes
        if node["id"].startswith("symbol:")}

    class Control:
        """The governed reads the map asks (#1360)."""

        def object_map_table_context(self, *_: Any) -> list[dict[str, Any]]:
            """The context read: the rows above."""
            return rows

        def index_object(self, code_symbol_id: int) -> dict[str, Any] | None:
            """code.f_index_object: the published symbol, or none."""
            return symbols.get(code_symbol_id)

    held = _schema(control=Control(), index_installation="admin", database_provider="postgres",
                   connection=SimpleNamespace(handle=lambda: "live", name="rey apps"))
    return held


def _listed(monkeypatch: pytest.MonkeyPatch, held: ObjectMap,
            schemas: dict[str, DatabaseSchema]) -> list[str]:
    """Another schema's live listing through the map's live connection; the schemas read."""
    read: list[str] = []

    def listing(conn: Any, connection: str, catalog: str, schema: str) -> DatabaseSchema:
        """DatabaseSchema.read: the canonical listing, recorded."""
        read.append(schema)
        return schemas[schema]

    monkeypatch.setattr(module.DatabaseSchema, "read", listing)
    return read


def _table(schema: str, name: str) -> DatabaseTable:
    """A live table of one schema."""
    return DatabaseTable(identity=DatabaseObjectIdentity(
        connection="rey apps", catalog="rey_apps", schema=schema, name=name))


def _held(held: ObjectMap, name: str) -> Any:
    """The mapped object a drawn name names."""
    return held._objects[held._drawn[name]]


# -- construction and retention ----------------------------------------------------


def test_every_object_of_the_schema_read_is_held_as_its_live_extension() -> None:
    """Each table is its MapTable, named by its name and its drawn id; built from the read.
    Its columns are map objects it holds (#1678): each held once, the table's own."""
    held = _schema()
    run = _held(held, "run")
    assert type(run) is MapTable and _held(held, "table:run") is run
    assert run.identity is held._database.table("run").identity
    assert {type(one) for one in held._objects.values()} == {MapTable, MapColumn}
    tables = [one for one in held._objects.values() if type(one) is MapTable]
    assert {one.map_identity: one for one in held._objects.values() if type(one) is MapColumn} == {
        column.map_identity: column for table in tables for column in table.columns}


def test_a_view_holds_its_columns_as_map_objects_named_by_their_nodes() -> None:
    """#1695: a listed view is its MapViewObject holding its columns as MapColumns, as a
    table does -- each held once, the view's own -- and a column's published node resolves
    to it through the one member-naming path."""
    identity = DatabaseObjectIdentity(connection="c", catalog="rey", schema="s", name="v")
    view = DatabaseView(identity=identity, columns=(
        DatabaseColumn(name="total", type="numeric", nullable=True, default=None, ordinal=1),))
    held = ObjectMap({"kind": "database_schema", "connection": "c", "catalog": "rey",
                      "schema": "s"}, SCHEMA_PROJECTION,
                     DatabaseSchema(connection="c", catalog="rey", schema="s", views=(view,)))
    mapped = held._objects[("s", "v", "view", "")]
    column = held._objects[("s", "v", "view", "", "total")]

    assert type(mapped) is MapViewObject and type(column) is MapColumn
    assert mapped.columns == (column,) and mapped.column("total") is column
    assert held.name_member("db:7", mapped.map_identity, "total") is True
    assert held.object_named("db:7") is column


def test_a_routine_holds_its_parameters_as_map_objects_named_by_their_rows() -> None:
    """#1696: a listed function is its MapFunction holding its parameters as MapParameters
    -- each a DatabaseParameter still, its facts unchanged, held once by its routine's
    identity and its name; a TABLE parameter, a column of the result, is one as well. The
    parameter row a lineage read states resolves to it; an INOUT parameter is one object.
    A routine whose parameters no source reported holds none."""
    def parameter(name: str, ordinal: int, mode: str) -> DatabaseParameter:
        """One live parameter."""
        return DatabaseParameter(name=name, ordinal=ordinal, type="bigint", mode=mode,
                                 has_default=False)

    live = (parameter("p_book", 1, "IN"), parameter("p_total", 2, "INOUT"),
            parameter("book_id", 3, "TABLE"))
    function = DatabaseFunction(identity=DatabaseRoutineIdentity(
        connection="c", catalog="rey", schema="s", name="f", signature="bigint"),
        parameters=live)
    unreported = DatabaseFunction(identity=DatabaseRoutineIdentity(
        connection="c", catalog="rey", schema="s", name="g", signature=""))
    held = ObjectMap({"kind": "database_schema", "connection": "c", "catalog": "rey",
                      "schema": "s"}, SCHEMA_PROJECTION,
                     DatabaseSchema(connection="c", catalog="rey", schema="s",
                                    functions=(function, unreported)))
    mapped = held._objects[("s", "f", "function", "bigint")]

    assert all(type(one) is MapParameter and isinstance(one, DatabaseParameter)
               for one in mapped.parameters)
    assert [one.to_dict() for one in mapped.parameters] == [one.to_dict() for one in live]
    assert all(held._objects[("s", "f", "function", "bigint", one.name)] is one
               for one in mapped.parameters)
    assert [one.name for one in mapped.inputs] == ["p_book", "p_total"]
    assert [one.name for one in mapped.outputs] == ["p_total", "book_id"]
    assert held._objects[("s", "g", "function", "")].parameters is None
    held._reading._hold_members({"columns": [
        {"id": "db:41", "schema": "s", "name": "f", "object_type": "function",
         "signature": "bigint", "column": "p_total", "data_type": "bigint", "ordinal": 2,
         "mode": "INOUT", "member_kind": "parameter"}]})
    assert held.object_named("db:41") is mapped.inputs[1] is mapped.outputs[0]
    assert held.member("db:41").name == "p_total"


def test_a_member_held_before_its_live_owner_becomes_the_live_member() -> None:
    """#1698: a published member is its MapDatabaseMember while no live object holds it;
    once its node resolves to the live column, that MapColumn is its one canonical object,
    retaining the published member -- the MapDatabaseMember is no longer held."""
    identity = DatabaseObjectIdentity(connection="c", catalog="rey", schema="s", name="t")
    table = DatabaseTable(identity=identity, columns=(
        DatabaseColumn(name="c", type="text", nullable=True, default=None, ordinal=1),))
    held = ObjectMap({"kind": "database_schema", "connection": "c", "catalog": "rey",
                      "schema": "s"}, SCHEMA_PROJECTION,
                     DatabaseSchema(connection="c", catalog="rey", schema="s", tables=(table,)))
    published = IndexedDatabaseObject("s", "t", "table", "").member("db:6", "column", "c",
                                                                    data_type="text")
    first = held.hold_member(published)
    assert type(first) is MapDatabaseMember and held.member("db:6") is first

    assert held.name_member("db:6", ("s", "t", "table", ""), "c") is True
    column = held.hold_member(published)

    assert type(column) is MapColumn and held.object_named("db:6") is column
    assert held.member("db:6") is published is column.published
    assert "db:6" not in held._objects
    assert column == held._objects[("s", "t", "table", "")].column("c")


def test_overloads_are_two_objects_by_their_signatures() -> None:
    """One routine name with two signatures is two retained objects."""
    def function(signature: str) -> DatabaseFunction:
        """One overload."""
        return DatabaseFunction(identity=DatabaseRoutineIdentity(
            connection="c", catalog="rey", schema="s", name="f", signature=signature))

    held = ObjectMap({"kind": "database_schema", "connection": "c", "catalog": "rey",
                      "schema": "s"}, SCHEMA_PROJECTION,
                     DatabaseSchema(connection="c", catalog="rey", schema="s",
                                    functions=(function("a integer"), function("a text"))))
    assert {key for key, one in held._objects.items() if type(one) is MapFunction} == {
        ("s", "f", "function", "a integer"), ("s", "f", "function", "a text")}


def test_one_object_however_it_is_drawn() -> None:
    """The focused table and a schema table drawn as a neighbour are the schema's objects."""
    held = _mapped(_db("db:2", "control", "run_log", "table"))
    held.focus(table="run")
    assert _held(held, "db:1") is _held(held, "run") is _held(held, "table:run")
    assert _held(held, "db:2") is _held(held, "run_log")


def test_an_object_in_another_schema_is_read_from_that_schemas_live_listing(monkeypatch) -> None:
    """Listed once; held live where the listing holds it, as its indexed reference where not."""
    held = _mapped(_db("db:5", "code", "installation", "table"),
                   _db("db:6", "code", "gone", "table"))
    read = _listed(monkeypatch, held, {"code": DatabaseSchema(
        connection="rey apps", catalog="rey_apps", schema="code",
        tables=(_table("code", "installation"),))})
    held.focus(table="run")
    assert read == ["code"]
    assert type(_held(held, "db:5")) is MapTable
    gone = _held(held, "db:6")
    assert type(gone) is MapIndexedDatabaseObject
    assert gone._identity() == ("code", "gone", "table", "")


def test_temp_tables_and_triggers_are_indexed_references_with_no_listing_read() -> None:
    """No live class answers them: the published identity, never a live read."""
    held = _mapped(_db("db:7", "pg_temp", "staged", "temp"),
                   _db("db:8", "control", "run_trg", "trigger", kind="code"))
    held.focus(table="run")
    for name, object_type in (("db:7", "temp"), ("db:8", "trigger")):
        one = _held(held, name)
        assert type(one) is MapIndexedDatabaseObject and one.object_type == object_type
        assert not one.is_routine and not one.IS_CODE_OBJECT


def test_a_failed_listing_is_a_failure_never_absence(monkeypatch) -> None:
    """A database error reading the live listing is raised; nothing is held for the object."""
    held = _mapped(_db("db:5", "code", "installation", "table"))

    def failing(*_: Any) -> DatabaseSchema:
        """The live listing fails."""
        raise DatabaseError("connection lost")

    monkeypatch.setattr(module.DatabaseSchema, "read", failing)
    with pytest.raises(DatabaseError):
        held.focus(table="run")
    assert ("code", "installation", "table", "") not in held._objects


def test_python_objects_are_their_published_index_objects() -> None:
    """A class, a function and a module variable, each through IndexObject.read."""
    held = _mapped(_symbol(11, "class"), _symbol(12, "function"), _symbol(13, "variable"))
    held.focus(table="run")
    assert type(_held(held, "symbol:11")) is MapClass
    assert type(_held(held, "symbol:12")) is MapCodeFunction
    assert type(_held(held, "symbol:13")) is MapIndexObject
    assert held._drawn["symbol:11"] == IndexIdentity(CODE_SYMBOL, 11)


def test_a_python_objects_identity_is_the_published_symbol_id_never_its_drawn_id() -> None:
    """The read's code_symbol_id names the symbol (#1482 C1); the drawn id is never parsed."""
    node = {**_symbol(11, "class"), "id": "symbol:999"}
    held = _mapped(node, published={11: _published(_symbol(11, "class"))})
    held.focus(table="run")
    assert held._drawn["symbol:999"] == IndexIdentity(CODE_SYMBOL, 11)


def test_a_python_node_the_read_states_no_symbol_id_for_is_refused() -> None:
    """No published code_symbol_id: refused, never recovered from the drawn id."""
    node = _symbol(11, "class")
    del node["identity"]["code_symbol_id"]
    held = _mapped(node, published={11: _published(_symbol(11, "class"))})
    with pytest.raises(AppError, match="code_symbol_id"):
        held.focus(table="run")


def test_an_unpublished_symbol_is_refused() -> None:
    """A drawn symbol the index does not publish is an error, never an empty object."""
    held = _mapped(_symbol(11, "class"), published={})
    with pytest.raises(AppError):
        held.focus(table="run")


# -- identity validation before registration ---------------------------------------


def test_a_database_object_of_another_identity_is_refused_before_it_is_held() -> None:
    """The object read must be the identity requested."""
    held = _schema()
    with pytest.raises(AppError):
        held._register(("control", "other", "table", ""), _table("control", "run_x"))
    assert ("control", "other", "table", "") not in held._objects


def test_a_symbol_read_as_another_symbol_is_refused() -> None:
    """The published symbol must be the one the node names."""
    node = _symbol(11, "class")
    held = _mapped(node, published={11: {**_published(node), "code_symbol_id": 99}})
    with pytest.raises(AppError):
        held.focus(table="run")
    assert IndexIdentity(CODE_SYMBOL, 11) not in held._objects


def test_an_object_with_no_mapped_extension_is_refused() -> None:
    """The exact-class check stays: an object of no mapped subject class is not held."""
    with pytest.raises(TypeError):
        _schema()._register(("control", "x", "table", ""), object())


# -- the state each object owns ------------------------------------------------------


def test_one_objects_state_applies_wherever_it_is_drawn() -> None:
    """Opened as its neighbour node, the table is open by every name it is drawn by."""
    held = _mapped(_db("db:2", "control", "run_log", "table"))
    held.focus(table="run")
    held._toggle_open("db:2")
    assert _held(held, "run_log").map_state.expanded
    assert {"db:2", "run_log", "table:run_log"} <= held.flagged("opened")
    assert held._focus["opened"] == ["db:2"]


def test_closing_an_object_removes_every_entry_naming_it() -> None:
    """Two names of one object, closed once by either: neither stays."""
    held = _mapped(_db("db:2", "control", "run_log", "table"))
    held.focus(table="run", opened=["run_log", "db:2"])
    held._toggle_open("db:2")
    assert held._focus["opened"] == []
    assert not _held(held, "run_log").map_state.expanded


def test_the_focus_keeps_its_order_and_names_exactly() -> None:
    """No identifier is normalized and the order is the one given: saved-layout keys hold."""
    held = _schema()
    held.focus(opened=["run_log", "table:run"])
    assert held.projection()["focus"]["opened"] == ["run_log", "table:run"]
    assert held.layout_scope().to_dict() == {"reading": SCHEMA_PROJECTION,
                                    "focus": {"opened": ["run_log", "table:run"]}}


def test_line_visibility_is_the_objects_and_keeps_the_focus_as_given() -> None:
    """Hidden lines are each named object's state; an empty list leaves the focus."""
    held = _mapped(_db("db:2", "control", "run_log", "table"))
    held.focus(table="run")
    held._toggle_connections("db:2", "hidden_connections")
    assert _held(held, "run_log").map_state.connections_hidden
    assert held._focus["hidden_connections"] == ["db:2"]
    held._toggle_connections("db:2", "hidden_connections")
    assert "hidden_connections" not in held._focus
    assert not _held(held, "run_log").map_state.connections_hidden


def test_maps_never_share_objects_or_state() -> None:
    """Two maps of one schema hold their own objects; one's state never reaches the other."""
    first, second = _schema(), _schema()
    first.focus(opened=["run"])
    assert _held(first, "run") is not _held(second, "run")
    assert _held(first, "run").map_state.expanded
    assert not _held(second, "run").map_state.expanded
