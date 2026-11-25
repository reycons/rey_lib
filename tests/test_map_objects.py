"""The mapped extensions (#1487): one object that is the canonical subject and a map object.

Pins the verified construction requirements (#1486) on the real extensions, each
object's own mapping state, the approved method dispositions, and the contract the
database extensions hold with ``IndexedDatabaseObject``: they use its governed
methods directly, and those methods read their ``_identity()``.
"""

from __future__ import annotations

import copy
import dataclasses
from typing import Any

import pytest

from rey_lib.db.database_objects import (
    DatabaseFunction, DatabaseObjectIdentity, DatabaseParameter, DatabaseProcedure,
    DatabaseRoutineIdentity, DatabaseTable, DatabaseView,
)
from rey_lib.errors.error_utils import AppError
from rey_lib.inferred_architecture.architecture_objects import (
    ArchitectureArea, ArchitectureObject,
)
from rey_lib.inferred_architecture.map_objects import (
    BaseMapObject, MapArchitectureArea, MapArchitectureObject, MapClass, MapCodeFunction,
    MapFunction, MapIndexedDatabaseObject, MapIndexObject, MapMethod, MapObjectState,
    MapProcedure, MapProperty, MapTable, MapViewObject,
)
from rey_lib.inferred_architecture.object_map import ObjectMap
from rey_lib.inferred_architecture.readings import OBJECT_PROJECTION
from rey_lib.repository_map.index_object import (
    CODE_SYMBOL, IndexClass, IndexFunction, IndexIdentity, IndexLocation, IndexMethod,
    IndexObject, IndexProperty,
)
from rey_lib.repository_map.indexed_database_object import IndexedDatabaseObject


def _table_identity(name: str = "orders") -> DatabaseObjectIdentity:
    """A table or view identity in one schema."""
    return DatabaseObjectIdentity(connection="c", catalog="rey", schema="sales", name=name)


def _routine_identity(name: str, signature: str) -> DatabaseRoutineIdentity:
    """A routine identity, its signature included."""
    return DatabaseRoutineIdentity(connection="c", catalog="rey", schema="sales", name=name,
                                   signature=signature)


def _parameter(name: str, ordinal: int, mode: str) -> DatabaseParameter:
    """One routine parameter."""
    return DatabaseParameter(name=name, ordinal=ordinal, type="bigint", mode=mode,
                             has_default=False)


def _location() -> IndexLocation:
    """Where an indexed symbol is published."""
    return IndexLocation(repository_key="rey", relative_path="pkg/mod.py", language="python",
                         revision="r1", working_tree_status="clean", start_line=1,
                         start_column=0, end_line=9, end_column=0, name_line=1,
                         name_column=6, code_file_id=1, repository_id=1)


def _index(cls: type, symbol_id: int, kind: str, *, owner: int | None = None,
           members: tuple[Any, ...] = ()) -> Any:
    """An index object of one canonical class, as IndexObject.read builds it."""
    return cls(code_symbol_id=symbol_id, symbol_kind=kind, name=f"n{symbol_id}",
               qualified_name=f"mod.n{symbol_id}", dotted_identity=f"pkg.mod.n{symbol_id}",
               is_public=True, location=_location(), returns_annotation=None,
               is_generator=False, owner_code_symbol_id=owner,
               owner_symbol_kind="class" if owner else None, members=members,
               outgoing=(), incoming=())


def _subjects() -> list[tuple[type, Any]]:
    """Every extension with one canonical subject it is built from."""
    return [
        (MapTable, DatabaseTable(identity=_table_identity(), columns=())),
        (MapViewObject, DatabaseView(identity=_table_identity("order_vw"), columns=())),
        (MapProcedure, DatabaseProcedure(identity=_routine_identity("p_load", "p_id bigint"),
                                         parameters=())),
        (MapFunction, DatabaseFunction(identity=_routine_identity("f_get", "p_id bigint"),
                                       parameters=())),
        (MapClass, _index(IndexClass, 1, "class")),
        (MapCodeFunction, _index(IndexFunction, 2, "function")),
        (MapMethod, _index(IndexMethod, 3, "method", owner=1)),
        (MapProperty, _index(IndexProperty, 4, "method", owner=1)),
    ]


class _Control:
    """Records the identity each governed index read is asked by."""

    def __init__(self) -> None:
        """No call asked yet."""
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def indexed_object_exists(self, *identity: Any) -> bool:
        """Records the existence read."""
        self.calls.append(("exists", identity))
        return True

    def indexed_object_related(self, *arguments: Any) -> list[dict[str, Any]]:
        """Records the relationship read; one dependency."""
        self.calls.append(("related", arguments))
        return [{"schema_name": "sales", "object_name": "customers", "object_type": "table",
                 "signature": None, "definition": "", "reference_kind": "select"}]

    def indexed_object_reached_by_code(self, *identity: Any) -> list[dict[str, Any]]:
        """Records the code-reach read; none."""
        self.calls.append(("reached", identity))
        return []


# -- construction (#1486 requirements on the real extensions) -----------------------


@pytest.mark.parametrize(("extension", "canonical"), _subjects())
def test_an_extension_is_its_subject_and_a_map_object(extension: type, canonical: Any) -> None:
    """Built from typed fields: the subject's class and BaseMapObject, the same field objects."""
    mapped = extension.mapped(canonical)
    assert type(mapped) is extension
    assert isinstance(mapped, type(canonical))
    assert isinstance(mapped, BaseMapObject)
    for one in dataclasses.fields(type(canonical)):
        assert getattr(mapped, one.name) is getattr(canonical, one.name)
    assert mapped == extension(**{one.name: getattr(canonical, one.name)
                                  for one in dataclasses.fields(type(canonical))})


@pytest.mark.parametrize(("extension", "canonical"), _subjects())
def test_the_canonical_subject_is_left_unchanged(extension: type, canonical: Any) -> None:
    """No class reassignment and no mapping state added to the subject."""
    extension.mapped(canonical)
    assert type(canonical) is extension.SUBJECT
    assert not hasattr(canonical, "map_state")


def test_only_the_exact_subject_class_builds_an_extension() -> None:
    """A subclass or another kind is refused -- nothing is re-typed on the way."""
    method = _index(IndexMethod, 3, "method", owner=1)
    with pytest.raises(TypeError):
        MapCodeFunction.mapped(method)
    with pytest.raises(TypeError):
        MapClass.mapped(_index(IndexFunction, 2, "function"))
    with pytest.raises(TypeError):
        MapTable.mapped(DatabaseView(identity=_table_identity(), columns=()))


def test_the_mapping_state_is_its_own_and_out_of_equality() -> None:
    """Each mapped object has its own state; equality and hashing ignore it."""
    canonical = DatabaseTable(identity=_table_identity(), columns=())
    first, second = MapTable.mapped(canonical), MapTable.mapped(canonical)
    assert first.map_state is not second.map_state
    first.toggle_open()
    assert first.map_state.expanded and not second.map_state.expanded
    assert first == second
    assert hash(first) == hash(second)


@pytest.mark.parametrize(("extension", "canonical"), _subjects())
@pytest.mark.parametrize("duplicate", [copy.copy, dataclasses.replace, copy.deepcopy],
                         ids=["copy", "replace", "deepcopy"])
def test_a_copy_holds_its_own_mapping_state(extension: type, canonical: Any,
                                            duplicate: Any) -> None:
    """A copy starts from the source's state but never shares it, either way round."""
    source = extension.mapped(canonical)
    source.toggle_open()
    duplicated = duplicate(source)
    assert type(duplicated) is extension
    assert duplicated.map_state is not source.map_state
    assert duplicated.map_state == source.map_state
    duplicated.toggle_connections()
    assert not source.map_state.connections_hidden
    source.toggle_open()
    assert duplicated.map_state.expanded


def test_a_state_given_at_construction_is_not_shared() -> None:
    """A state passed to the constructor is copied, never held by two objects."""
    given = MapObjectState(expanded=True)
    mapped = MapTable(identity=_table_identity(), columns=(), map_state=given)
    assert mapped.map_state is not given
    assert mapped.map_state == given


def test_a_replaced_copy_keeps_the_subject_fields() -> None:
    """replace still changes only the named subject field."""
    source = MapTable.mapped(DatabaseTable(identity=_table_identity(), columns=()))
    renamed = dataclasses.replace(source, identity=_table_identity("invoices"))
    assert renamed.identity.name == "invoices" and source.identity.name == "orders"
    assert renamed.columns is source.columns


def test_the_mapping_state_is_keyword_only() -> None:
    """Never taken positionally: the subject's own fields keep their order."""
    one = next(f for f in dataclasses.fields(MapProcedure) if f.name == "map_state")
    assert one.kw_only and not one.compare
    assert [f.name for f in dataclasses.fields(MapProcedure) if not f.kw_only] == [
        f.name for f in dataclasses.fields(DatabaseProcedure) if not f.kw_only]


# -- mapping state and method dispositions ------------------------------------------


def test_toggles_flip_only_their_own_state() -> None:
    """toggle_open flips expansion, toggle_connections the column lines."""
    mapped = MapFunction.mapped(DatabaseFunction(identity=_routine_identity("f", ""),
                                                 parameters=()))
    mapped.toggle_open()
    assert mapped.map_state == MapObjectState(expanded=True)
    mapped.toggle_connections()
    mapped.toggle_open()
    assert mapped.map_state == MapObjectState(connections_hidden=True)


def test_each_state_has_its_objects_absolute_setter() -> None:
    """The object owns every flag of its state and the operation setting it (#1482 D5)."""
    mapped = MapFunction.mapped(DatabaseFunction(identity=_routine_identity("f", ""),
                                                 parameters=()))
    mapped.set_open(True)
    mapped.set_column_connections_hidden(True)
    mapped.set_relationship_connections_hidden(True)
    mapped.set_neighbours_shown(True)
    assert mapped.map_state == MapObjectState(True, True, True, True)
    mapped.set_open(True)
    mapped.set_relationship_connections_hidden(False)
    assert mapped.map_state == MapObjectState(expanded=True, connections_hidden=True,
                                              neighbours_shown=True)
    assert (mapped.is_open, mapped.are_column_connections_hidden,
            mapped.are_relationship_connections_hidden, mapped.are_neighbours_shown) == (
        True, True, False, True)


def test_opens_and_kind_facts() -> None:
    """Tables, views and routines contain members; a class opens on published members."""
    by_class = {extension: extension.mapped(canonical) for extension, canonical in _subjects()}
    assert by_class[MapTable].opens and by_class[MapViewObject].opens
    assert by_class[MapProcedure].opens and by_class[MapFunction].opens
    assert not by_class[MapClass].opens
    assert not by_class[MapCodeFunction].opens
    assert {e for e in by_class if e.IS_ROUTINE} == {MapProcedure, MapFunction}
    # A code object is a code-index symbol, never a database object (#1488 J).
    assert {e for e in by_class if e.IS_CODE_OBJECT} == {
        MapClass, MapCodeFunction, MapMethod, MapProperty}


def test_map_identity() -> None:
    """The retention identity (#1482 D6): schema, name, type and signature for a database
    object; the published identity for code."""
    by_class = {extension: extension.mapped(canonical) for extension, canonical in _subjects()}
    assert by_class[MapTable].map_identity == ("sales", "orders", "table", "")
    assert by_class[MapFunction].map_identity == ("sales", "f_get", "function", "p_id bigint")
    assert by_class[MapClass].map_identity == IndexIdentity(CODE_SYMBOL, 1)


def test_member_groups_inputs_then_outputs_with_return_members() -> None:
    """INOUT is in both; return members follow the output parameters; empty groups drop."""
    routine = DatabaseFunction(
        identity=_routine_identity("f", "p_a bigint, INOUT p_b bigint"),
        parameters=(_parameter("p_a", 1, "IN"), _parameter("p_b", 2, "INOUT"),
                    _parameter("p_c", 3, "OUT")))
    mapped = MapFunction.mapped(routine)
    groups = mapped.member_groups(returns=("total",))
    assert [label for label, _ in groups] == ["Inputs", "Outputs"]
    assert [one.name for one in groups[0][1]] == ["p_a", "p_b"]
    assert [getattr(one, "name", one) for one in groups[1][1]] == ["p_b", "p_c", "total"]
    only_inputs = MapProcedure.mapped(DatabaseProcedure(
        identity=_routine_identity("p", "p_a bigint"), parameters=(_parameter("p_a", 1, "IN"),)))
    assert [label for label, _ in only_inputs.member_groups()] == ["Inputs"]


# -- the contract with IndexedDatabaseObject ----------------------------------------


@pytest.mark.parametrize("extension", [MapTable, MapViewObject, MapProcedure, MapFunction])
def test_database_extensions_use_the_governed_methods_themselves(extension: type) -> None:
    """The same functions, no IndexedDatabaseObject instance and no other superclass."""
    for name in ("is_indexed", "related", "reached_by_code"):
        assert extension.__dict__[name] is IndexedDatabaseObject.__dict__[name]
    assert not issubclass(extension, IndexedDatabaseObject)
    assert "indexed" not in {f.name for f in dataclasses.fields(extension)}


@pytest.mark.parametrize(("extension", "canonical", "expected"), [
    (MapTable, DatabaseTable(identity=_table_identity(), columns=()),
     ("sales", "orders", "table", "")),
    (MapViewObject, DatabaseView(identity=_table_identity("order_vw"), columns=()),
     ("sales", "order_vw", "view", "")),
    (MapProcedure, DatabaseProcedure(identity=_routine_identity("p_load", "p_id bigint"),
                                     parameters=()),
     ("sales", "p_load", "procedure", "p_id bigint")),
    (MapFunction, DatabaseFunction(identity=_routine_identity("f_get", "p_id bigint"),
                                   parameters=()),
     ("sales", "f_get", "function", "p_id bigint")),
])
def test_identity_is_the_shape_indexed_database_object_asks_by(
        extension: type, canonical: Any, expected: tuple[str, ...]) -> None:
    """_identity() equals IndexedDatabaseObject's own for the same subject, signature included."""
    mapped = extension.mapped(canonical)
    assert mapped._identity() == expected
    assert mapped._identity() == IndexedDatabaseObject(*expected)._identity()


def test_the_governed_reads_are_asked_by_the_mapped_identity() -> None:
    """is_indexed, related and reached_by_code reach Control with its own identity."""
    mapped = MapFunction.mapped(DatabaseFunction(
        identity=_routine_identity("f_get", "p_id bigint"), parameters=()))
    control = _Control()
    identity = ("sales", "f_get", "function", "p_id bigint")
    assert mapped.is_indexed(control) is True
    related = mapped.related(control, reverse=False)
    assert mapped.reached_by_code(control) == ()
    assert control.calls == [("exists", identity), ("related", (*identity, False)),
                             ("reached", identity)]
    assert [(one.schema, one.name, one.signature) for one in related] == [
        ("sales", "customers", "")]


# -- the indexed and general extensions (#1488) ------------------------------------


def test_of_builds_the_extension_of_the_objects_exact_class() -> None:
    """Each canonical class has one mapped extension; an object of no subject class has none."""
    for extension, canonical in _subjects():
        assert type(BaseMapObject.of(canonical)) is extension
    with pytest.raises(TypeError):
        BaseMapObject.of(object())


@pytest.mark.parametrize(("object_type", "routine"), [
    ("temp", False), ("trigger", False), ("table", False), ("view", False),
    ("procedure", True), ("function", True),
])
def test_an_indexed_reference_is_classified_by_its_published_type(object_type: str,
                                                                  routine: bool) -> None:
    """A database object, never a code object; a routine only where its type is one's."""
    reference = IndexedDatabaseObject("pg_temp", "staged", object_type, "")
    mapped = BaseMapObject.of(reference)
    assert type(mapped) is MapIndexedDatabaseObject
    assert not mapped.IS_CODE_OBJECT
    assert mapped.is_routine is routine
    assert mapped._identity() == reference._identity()
    assert mapped.map_identity == ("pg_temp", "staged", object_type, "")
    assert mapped.label == reference.label


def test_the_general_extension_keeps_the_published_symbol() -> None:
    """A module variable is its IndexObject: identity, location and relationships kept."""
    variable = _index(IndexObject, 21, "variable")
    mapped = BaseMapObject.of(variable)
    assert type(mapped) is MapIndexObject and mapped.IS_CODE_OBJECT
    assert mapped.map_identity == IndexIdentity(CODE_SYMBOL, 21)
    assert mapped.location is variable.location and mapped.outgoing is variable.outgoing


def test_routines_report_is_routine_from_their_class() -> None:
    """The instance fact follows the class fact for every live and code extension."""
    for extension, canonical in _subjects():
        assert extension.mapped(canonical).is_routine is extension.IS_ROUTINE


@pytest.mark.parametrize(("object_type", "opens"), [
    ("table", True), ("temp", True), ("view", True), ("function", True), ("procedure", True),
    ("trigger", False),
])
def test_an_indexed_reference_opens_by_its_canonical_type(object_type: str, opens: bool) -> None:
    """The indexed reference owns opens (#1494): a type whose canonical type contains members
    opens -- a temporary table is a table -- a trigger does not."""
    from rey_lib.db.database_objects import DatabaseTable, DatabaseTemporaryTable

    assert issubclass(DatabaseTemporaryTable, DatabaseTable)
    reference = BaseMapObject.of(IndexedDatabaseObject("pg_temp", "staged", object_type, ""))
    assert reference.opens is opens


# -- the inferred architecture's canonical objects (#1633, #1635) --------------------

_AREA_ROW = {"inferred_architecture_area_id": 7, "inferred_architecture_generation_id": 1,
             "area_key": "data_loading", "area_label": "Data loading", "claim_count": 2,
             "internal_relationship_count": 1, "crossing_relationship_count": 0,
             "statement": "Sources, transforms and targets.", "sort_order": 40}
_PLACEMENTS = [{"canonical_object_id": 3, "inferred_architecture_area_id": 7},
               {"canonical_object_id": 1, "inferred_architecture_area_id": 7},
               {"canonical_object_id": 9, "inferred_architecture_area_id": 8}]
_CLAIM_ROW = {"canonical_object_id": 3, "object_key": "rey_lib:Source", "responsibility": "Reads.",
              "evaluation_outcome": "supported", "evaluation_reason": "Indexed.",
              "owner_code_symbol_id": 42, "owner_qualified_name": "Source", "owner_kind": "class",
              "owner_subject_id": "rey_lib/rey_lib/load/source.py", "public_seam": "read",
              "must_not_bypass": "", "consumer_files": 4, "dependencies": 2, "unresolved_edges": 0}


def test_an_area_owns_its_published_statement_order_and_members() -> None:
    area = ArchitectureArea.from_rows(_AREA_ROW, _PLACEMENTS)
    assert (area.area_id, area.area_key, area.label, area.statement, area.sort_order) == (
        7, "data_loading", "Data loading", "Sources, transforms and targets.", 40)
    # Its membership is its own: only its placements, in id order.
    assert area.members == (1, 3)
    assert area.identity == ("inferred_architecture_area", 7) and not area.is_empty


def test_an_area_read_without_its_statement_is_refused() -> None:
    with pytest.raises(AppError, match="statement"):
        ArchitectureArea.from_rows({k: v for k, v in _AREA_ROW.items() if k != "statement"}, [])


def test_an_object_owns_its_evaluation_and_physical_identity() -> None:
    logical = ArchitectureObject.from_row(_CLAIM_ROW)
    assert logical.identity == ("canonical_object", 3)
    assert (logical.evaluation_outcome, logical.owner_code_symbol_id, logical.owner_subject_id) == (
        "supported", 42, "rey_lib/rey_lib/load/source.py")
    assert logical.label == "Source"
    # No area membership is repeated on the object.
    assert not hasattr(logical, "members")


def test_their_map_extensions_are_built_from_them_and_open_only_with_members() -> None:
    area = BaseMapObject.of(ArchitectureArea.from_rows(_AREA_ROW, _PLACEMENTS))
    empty = BaseMapObject.of(ArchitectureArea.from_rows(
        {**_AREA_ROW, "inferred_architecture_area_id": 5}, []))
    logical = BaseMapObject.of(ArchitectureObject.from_row(_CLAIM_ROW))
    assert type(area) is MapArchitectureArea and type(logical) is MapArchitectureObject
    assert area.opens and not empty.opens
    assert area.map_identity == ("inferred_architecture_area", 7)


def test_the_architecture_map_holds_one_object_per_identity() -> None:
    held = ObjectMap({"kind": "inferred_architecture", "installation": "local"}, OBJECT_PROJECTION, {
        "areas": [_AREA_ROW], "placements": _PLACEMENTS, "claims": [_CLAIM_ROW],
        "relationships": [], "area_links": []})
    area = held.object_named("area:7")
    assert type(area) is MapArchitectureArea and area.members == (1, 3)
    assert held.object_named("claim:3") is held.object_named("claim:3")
    assert type(held.object_named("claim:3")) is MapArchitectureObject

