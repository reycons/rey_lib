"""The construction contract of the mapped extensions, verified before migration (#1486, #1482).

#1482 approves MapTable(DatabaseTable, BaseMapObject), MapViewObject(DatabaseView,
...), MapProcedure(DatabaseProcedure, ...), MapFunction(DatabaseFunction, ...) and
MapClass / MapCodeFunction / MapMethod / MapProperty over the IndexObject hierarchy,
with one construction contract: each base initialized once, frozen canonical fields,
typed identities and members kept without serialization, inherited behaviour and
factories unchanged. Before #1487 builds them, this states -- against the real
classes, with in-memory probes standing in for the extensions -- the construction
facts the contract rests on. The probes are evidence, not the implementation: they
live here only, and no database or index class is modified.
"""
from __future__ import annotations

import inspect
from dataclasses import FrozenInstanceError, dataclass, field, fields, is_dataclass
from typing import Any

import pytest

from rey_lib.db import database_objects
from rey_lib.db.database_objects import (
    DatabaseFunction, DatabaseObjectIdentity, DatabaseParameter, DatabaseProcedure,
    DatabaseRoutineIdentity, DatabaseTable, DatabaseView,
)
from rey_lib.repository_map.index_object import (
    CLASS_ATTRIBUTE, IndexCallable, IndexClass, IndexClassAttribute, IndexFunction,
    IndexLocation, IndexMember, IndexMethod, IndexObject, IndexOwnedSymbol, IndexProperty,
    IndexRelationship,
)

# -- probes: stand-ins for BaseMapObject and the extensions, here only ---------------


def _new_state() -> dict[str, Any]:
    _new_state.calls += 1  # type: ignore[attr-defined]
    return {}


_new_state.calls = 0  # type: ignore[attr-defined]


@dataclass(frozen=True)
class _BaseProbe:
    """A mapping base as a frozen dataclass: its per-instance mapping state is its own
    field -- keyword-only, so it follows any subject's fields; out of eq and hash."""

    map_state: dict[str, Any] = field(default_factory=_new_state, compare=False, kw_only=True)


class _CountingMixin:
    """A mapping base with its own __init__, counting how often it runs."""

    inits = 0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        type(self).inits += 1


@dataclass(frozen=True)
class _MapTable(DatabaseTable, _BaseProbe):
    pass


@dataclass(frozen=True)
class _MapView(DatabaseView, _BaseProbe):
    pass


@dataclass(frozen=True)
class _MapProcedure(DatabaseProcedure, _BaseProbe):
    pass


@dataclass(frozen=True)
class _MapFunction(DatabaseFunction, _BaseProbe):
    pass


@dataclass(frozen=True)
class _MapClass(IndexClass, _BaseProbe):
    pass


@dataclass(frozen=True)
class _MapMethod(IndexMethod, _BaseProbe):
    pass


@dataclass(frozen=True)
class _MapCodeFunction(IndexFunction, _BaseProbe):
    pass


@dataclass(frozen=True)
class _MapProperty(IndexProperty, _BaseProbe):
    pass


def _mapped(extension: type, canonical: Any) -> Any:
    """An extension built directly from a canonical object's typed fields: the same
    field objects, no serialization."""
    return extension(**{one.name: getattr(canonical, one.name)
                        for one in fields(type(canonical)) if one.init})


# -- canonical subjects as the database reads build them --------------------------

_ROUTINE = DatabaseRoutineIdentity(connection="rey apps", catalog="rey_apps", schema="app",
                                   name="f_total", signature="bigint")
_OVERLOAD = DatabaseRoutineIdentity(connection="rey apps", catalog="rey_apps", schema="app",
                                    name="f_total", signature="bigint, text")
_PARAMETERS = (DatabaseParameter(name="p_book", ordinal=1, type="bigint", mode="IN",
                                 has_default=False),
               DatabaseParameter(name="total", ordinal=2, type="numeric", mode="OUT",
                                 has_default=False))
_FUNCTION = DatabaseFunction(identity=_ROUTINE, ddl="(the function's ddl)",
                             invocation="(its rendered call)", parameters=_PARAMETERS,
                             returns_rows=True)
_TABLE_IDENTITY = DatabaseObjectIdentity(connection="rey apps", catalog="rey_apps",
                                         schema="app", name="book")


def _index_method() -> IndexMethod:
    place = IndexLocation(repository_key="rey_lib", relative_path="rey_lib/x.py",
                          language="python", revision="cf87674", working_tree_status="clean",
                          start_line=10, start_column=4, end_line=20, end_column=0,
                          name_line=10, name_column=8, code_file_id=7, repository_id=3)
    call = IndexRelationship(code_relationship_id=90, edge_kind="call", source_code_symbol_id=2,
                             target_code_symbol_id=None, target_code_file_id=None,
                             source_identity="a", target_identity="b", to_reference="b()",
                             target_kind="", resolution="external", is_resolved=False,
                             is_test=False, source_line=11, source_column=8)
    return IndexMethod(code_symbol_id=2, symbol_kind="method", name="total",
                       qualified_name="Book.total", dotted_identity="x.Book.total",
                       is_public=True, location=place, returns_annotation="int",
                       is_generator=False, owner_code_symbol_id=1, owner_symbol_kind="class",
                       members=(), outgoing=(call,), incoming=())


# -- the facts ----------------------------------------------------------------------


def test_every_canonical_subject_is_a_frozen_dataclass() -> None:
    for subject in (DatabaseTable, DatabaseView, DatabaseProcedure, DatabaseFunction,
                    IndexObject, IndexClass, IndexMethod, IndexMember, IndexProperty):
        assert is_dataclass(subject) and subject.__dataclass_params__.frozen, subject


def test_a_generated_database_constructor_initializes_no_second_base() -> None:
    @dataclass(frozen=True)
    class _WithInit(DatabaseFunction, _CountingMixin):
        pass

    _CountingMixin.inits = 0
    _WithInit(identity=_ROUTINE)
    # The dataclass __init__ never calls super().__init__: a mapping base cannot rely on
    # its own __init__ running.
    assert _CountingMixin.inits == 0


def test_a_mapping_base_field_is_initialized_exactly_once_per_instance_and_isolated() -> None:
    before = _new_state.calls  # type: ignore[attr-defined]
    first, second = _mapped(_MapFunction, _FUNCTION), _mapped(_MapFunction, _FUNCTION)
    assert _new_state.calls - before == 2  # type: ignore[attr-defined]
    first.map_state["selected"] = True
    assert second.map_state == {}
    assert first.map_state is not second.map_state


def test_every_approved_extension_constructs_with_both_capabilities() -> None:
    method = _index_method()
    published = {one.name: getattr(method, one.name) for one in fields(IndexObject) if one.init}
    mapped = [_mapped(_MapTable, DatabaseTable(identity=_TABLE_IDENTITY)),
              _mapped(_MapView, DatabaseView(identity=_TABLE_IDENTITY)),
              _mapped(_MapProcedure, DatabaseProcedure(identity=_ROUTINE)),
              _mapped(_MapFunction, _FUNCTION),
              _mapped(_MapMethod, method),
              _mapped(_MapCodeFunction, IndexFunction(**published)),
              _mapped(_MapProperty, IndexProperty(**published))]
    for one, canonical in zip(mapped, (DatabaseTable, DatabaseView, DatabaseProcedure,
                                       DatabaseFunction, IndexMethod, IndexFunction,
                                       IndexProperty)):
        assert isinstance(one, canonical) and isinstance(one, _BaseProbe)
        assert one.map_state == {}


def test_the_canonical_fields_and_objects_are_kept_without_serialization(monkeypatch) -> None:
    def refuse(*_: Any) -> Any:
        raise AssertionError("serialized")

    monkeypatch.setattr(DatabaseFunction, "to_dict", refuse)
    mapped = _mapped(_MapFunction, _FUNCTION)
    assert mapped.identity is _FUNCTION.identity
    assert mapped.parameters is _FUNCTION.parameters
    assert (mapped.ddl, mapped.invocation, mapped.returns_rows) == (
        _FUNCTION.ddl, _FUNCTION.invocation, True)


def test_the_canonical_fields_stay_frozen() -> None:
    mapped = _mapped(_MapFunction, _FUNCTION)
    with pytest.raises(FrozenInstanceError):
        mapped.returns_rows = False  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        mapped.map_state = {}  # type: ignore[misc]
    assert mapped.__class__ is _MapFunction


def test_inherited_database_behaviour_is_unchanged() -> None:
    mapped = _mapped(_MapFunction, _FUNCTION)
    assert (mapped.label, [one.name for one in mapped.inputs],
            [one.name for one in mapped.outputs]) == ("f_total", ["p_book"], ["total"])
    # How it is invoked is its own return characteristic, as for the canonical function.
    assert database_objects._function_shape(mapped) == database_objects._function_shape(_FUNCTION)
    assert (_MapFunction.KIND, _MapFunction.MEMBERS) == ("functions", "parameters")


def test_overloads_stay_distinct_objects() -> None:
    first = _mapped(_MapFunction, _FUNCTION)
    second = _mapped(_MapFunction, DatabaseFunction(identity=_OVERLOAD, returns_rows=False))
    assert first.identity != second.identity and first != second


def test_a_mapped_object_equals_another_of_its_extension_but_not_its_canonical_subject() -> None:
    # dataclass __eq__ requires the same class: mapped and canonical are never equal,
    # two mappings of one subject are (the mapping state is out of eq and hash).
    one, two = _mapped(_MapFunction, _FUNCTION), _mapped(_MapFunction, _FUNCTION)
    two.map_state["selected"] = True
    assert one == two and hash(one) == hash(two)
    assert one != _FUNCTION


def test_table_and_view_read_factories_return_the_original_types() -> None:
    # DatabaseTable.read / DatabaseView.read build through _table / _view, which construct
    # the canonical class itself: a subclass's read returns the original type, so an
    # extension is built from the read's fields, never by reading as the subclass.
    assert "return DatabaseTable(" in inspect.getsource(database_objects._table)
    assert "return DatabaseView(" in inspect.getsource(database_objects._view)
    assert "_view(" in inspect.getsource(DatabaseView.read)


def test_routine_factories_build_the_given_class_but_check_the_exact_class() -> None:
    # _read_routine / _routines construct the class they are given ...
    assert "build(" in inspect.getsource(database_objects._routines)
    # ... while the return characteristic is given only to the exact DatabaseFunction:
    # read as an extension, a function would lose returns_rows (and could not be invoked).
    entry = {"returns_rows": True}
    assert database_objects._return_characteristics(DatabaseFunction, entry) == {
        "returns_rows": True}
    assert database_objects._return_characteristics(_MapFunction, entry) == {}


def test_resolving_a_routine_as_an_extension_would_ask_the_wrong_listing() -> None:
    asked: list[str] = []

    class _Adapter:
        def list_procedures(self, conn: Any, schema: str) -> list[dict[str, Any]]:
            asked.append("procedures")
            return [{"name": "p_settle", "signature": ""}]

        def list_functions(self, conn: Any, schema: str) -> list[dict[str, Any]]:
            asked.append("functions")
            return []

    database_objects._resolved_routine(DatabaseProcedure, None, "app.p_settle", _Adapter())
    assert asked == ["procedures"]
    # The exact-class test (owner is DatabaseProcedure) sends an extension to functions.
    with pytest.raises(Exception):
        database_objects._resolved_routine(_MapProcedure, None, "app.p_settle", _Adapter())
    assert asked == ["procedures", "functions"]


def test_the_index_method_diamond_constructs_once_with_both_bases() -> None:
    order = _MapMethod.__mro__
    assert order.index(IndexMethod) < order.index(IndexCallable) < order.index(IndexMember) \
        < order.index(IndexObject) < order.index(_BaseProbe)
    mapped = _mapped(_MapMethod, _index_method())
    assert isinstance(mapped, IndexCallable) and isinstance(mapped, IndexMember)
    assert mapped.outgoing[0].target_knowledge.value == "unknown"
    assert mapped.identity.id == 2


def test_index_members_and_class_attributes_keep_their_identities() -> None:
    attribute = IndexClassAttribute(code_class_attribute_id=501, owner_code_symbol_id=1,
                                    name="timeout", ordinal=0, declaration_form="class_attribute",
                                    is_annotated=True, has_default=True, is_optional=False,
                                    annotation="int", modifiers=())
    owned = IndexOwnedSymbol(code_symbol_id=2, symbol_kind="method", name="total",
                             qualified_name="Book.total", start_line=10, owner_code_symbol_id=1)
    method = _index_method()
    book = IndexClass(code_symbol_id=1, symbol_kind="class", name="Book", qualified_name="Book",
                      dotted_identity="x.Book", is_public=True, location=method.location,
                      returns_annotation=None, is_generator=False, owner_code_symbol_id=None,
                      owner_symbol_kind=None, members=(owned,), outgoing=(), incoming=(),
                      class_attributes=(attribute,))
    mapped = _mapped(_MapClass, book)
    assert mapped.members is book.members and mapped.class_attributes is book.class_attributes
    member = IndexMember.from_class_attribute(mapped, attribute)
    assert (member.identity.kind, member.code_symbol_id, member.attribute) == (
        CLASS_ATTRIBUTE, None, attribute)
