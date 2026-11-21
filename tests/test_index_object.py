"""The canonical IndexObject over the published code index (#1485, #1482).

Read by the symbol's governed id through the control map's get_index_object
(code.f_index_object), never by a name; its concrete type is the index's answer
-- published kind and owner. Present, confirmed-absent and unknown knowledge
stay apart, and property classification is unknown until it is published.
The rows here are shaped as code.f_index_object returns them.
"""
from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from rey_lib.repository_map import index_object as module
from rey_lib.repository_map.index_object import (
    IndexCallable, IndexClass, IndexFunction, IndexMember, IndexMethod, IndexObject,
    IndexProperty, Knowledge,
)

_LOCATION = {"repository_key": "rey_lib", "relative_path": "rey_lib/control/control.py",
             "language": "python", "revision": "9bc9256", "working_tree_status": "dirty",
             "start_line": 40, "start_column": 0, "end_line": 900, "end_column": 0,
             "name_line": 40, "name_column": 6, "code_file_id": 7, "repository_id": 3}


def _row(code_symbol_id: int, kind: str, name: str, *, owner: tuple[int, str] | None = None,
         members: list[dict[str, Any]] | None = None, outgoing: list[dict[str, Any]] | None = None,
         incoming: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """One row as code.f_index_object returns it."""
    return {"code_symbol_id": code_symbol_id, "symbol_kind": kind, "name": name,
            "qualified_name": name, "dotted_identity": f"rey_lib.control.control.{name}",
            "is_public": True, "returns_annotation": None, "is_generator": False,
            **_LOCATION, "owner_code_symbol_id": owner[0] if owner else None,
            "owner_symbol_kind": owner[1] if owner else None,
            "members": members or [], "outgoing": outgoing or [], "incoming": incoming or [],
            "class_attributes": _ATTRIBUTES if code_symbol_id == 1 else []}


def _edge(relationship: int, source: int, target: int | None, resolution: str) -> dict[str, Any]:
    return {"code_relationship_id": relationship, "edge_kind": "call",
            "source_code_symbol_id": source, "target_code_symbol_id": target,
            "target_code_file_id": None, "source_identity": "a", "target_identity": "b",
            "to_reference": "b()", "target_kind": "function" if target else "",
            "resolution": resolution, "is_resolved": target is not None, "is_test": False,
            "source_line": 41, "source_column": 8}


#: Control's published class attributes (code.class_attribute): their own identity.
_ATTRIBUTES = [
    {"code_class_attribute_id": 501, "name": "timeout", "ordinal": 0,
     "declaration_form": "class_attribute", "is_annotated": True, "has_default": True,
     "is_optional": False, "annotation": "int", "modifiers": []},
    {"code_class_attribute_id": 502, "name": "run_log", "ordinal": 1,
     "declaration_form": "annotated_assignment", "is_annotated": True, "has_default": False,
     "is_optional": False, "annotation": "RunLog", "modifiers": []},
]

ROWS = {
    1: _row(1, "class", "Control",
            members=[{"code_symbol_id": 2, "symbol_kind": "method", "name": "index_object",
                      "qualified_name": "Control.index_object", "start_line": 50},
                     {"code_symbol_id": 3, "symbol_kind": "variable", "name": "timeout",
                      "qualified_name": "Control.timeout", "start_line": 45}],
            incoming=[_edge(90, 4, 1, "import")]),
    8: _row(8, "class", "Plain"),
    2: _row(2, "method", "Control.index_object", owner=(1, "class"),
            outgoing=[_edge(91, 2, 5, "caller_class"), _edge(92, 2, None, "external")]),
    3: _row(3, "variable", "Control.timeout", owner=(1, "class")),
    4: _row(4, "function", "make_control"),
    5: _row(5, "variable", "DEFAULT"),
    6: _row(6, "re_export", "Control"),
}


class _Control:
    """The shared Control's governed read, as an IndexObject asks it."""

    def __init__(self) -> None:
        self.asked: list[int] = []

    def index_object(self, code_symbol_id: int) -> dict[str, Any] | None:
        self.asked.append(code_symbol_id)
        return ROWS.get(code_symbol_id)


def _read(code_symbol_id: int) -> IndexObject | None:
    return IndexObject.read(_Control(), code_symbol_id)


def test_each_published_kind_is_its_concrete_type_by_kind_and_owner() -> None:
    assert type(_read(1)) is IndexClass
    assert type(_read(2)) is IndexMethod
    assert type(_read(3)) is IndexMember          # an attribute its class owns
    assert type(_read(4)) is IndexFunction
    assert type(_read(5)) is IndexObject          # a variable no class owns
    assert type(_read(6)) is IndexObject          # a re-export
    assert (_read(5).symbol_kind, _read(6).symbol_kind) == ("variable", "re_export")


def test_a_method_is_both_a_callable_and_a_member() -> None:
    method = _read(2)
    assert isinstance(method, IndexCallable) and isinstance(method, IndexMember)
    assert IndexMethod.__mro__[:4] == (IndexMethod, IndexCallable, IndexMember, IndexObject)


def test_it_is_read_by_its_governed_id_and_none_names_nothing() -> None:
    control = _Control()
    assert IndexObject.read(control, 2).code_symbol_id == 2
    assert IndexObject.read(control, 99) is None
    assert control.asked == [2, 99]


def test_identity_provenance_owner_members_and_relationships_are_kept() -> None:
    control_class, method = _read(1), _read(2)
    assert (method.location.revision, method.location.working_tree_status,
            method.location.relative_path, method.location.name_column) == (
        "9bc9256", "dirty", "rey_lib/control/control.py", 6)
    assert (method.owner_code_symbol_id, method.owner_symbol_kind) == (1, "class")
    assert [(one.code_symbol_id, one.symbol_kind) for one in control_class.members] == [
        (2, "method"), (3, "variable")]
    assert [one.code_relationship_id for one in control_class.incoming] == [90]
    assert [(one.target_code_symbol_id, one.resolution) for one in method.outgoing] == [
        (5, "caller_class"), (None, "external")]


def test_present_absent_and_unknown_knowledge_stay_apart() -> None:
    control_class, method, function = _read(1), _read(2), _read(4)
    assert (method.owner_knowledge, function.owner_knowledge) == (Knowledge.PRESENT, Knowledge.ABSENT)
    assert (control_class.members_knowledge, function.members_knowledge) == (
        Knowledge.PRESENT, Knowledge.ABSENT)
    # An unresolved relationship's target is unknown -- kept with why, never guessed.
    assert [one.target_knowledge for one in method.outgoing] == [Knowledge.PRESENT,
                                                                 Knowledge.UNKNOWN]


def test_property_classification_is_unknown_and_never_inferred() -> None:
    # A name that reads like an accessor changes nothing: classification is published or unknown.
    ROWS[7] = _row(7, "method", "Control.is_open", owner=(1, "class"))
    try:
        assert all(one.property_classification is Knowledge.UNKNOWN
                   for one in (_read(1), _read(2), _read(7)))
        assert not any(isinstance(_read(one), IndexProperty) for one in ROWS)
    finally:
        del ROWS[7]


def test_a_class_lists_its_symbol_members_and_its_class_attributes_by_their_own_identity() -> None:
    from rey_lib.repository_map.index_object import CLASS_ATTRIBUTE, CODE_SYMBOL, IndexIdentity

    control_class = _read(1)
    assert [one.identity for one in control_class.class_members] == [
        IndexIdentity(CODE_SYMBOL, 2), IndexIdentity(CODE_SYMBOL, 3),
        IndexIdentity(CLASS_ATTRIBUTE, 501), IndexIdentity(CLASS_ATTRIBUTE, 502)]
    assert [(one.name, one.ordinal, one.declaration_form, one.annotation)
            for one in control_class.class_attributes] == [
        ("timeout", 0, "class_attribute", "int"), ("run_log", 1, "annotated_assignment", "RunLog")]


def test_a_class_attribute_is_an_index_member_with_no_manufactured_symbol_identity() -> None:
    from rey_lib.repository_map.index_object import CLASS_ATTRIBUTE, IndexIdentity

    control_class = _read(1)
    timeout = control_class.attribute_members[0]
    assert type(timeout) is IndexMember
    assert timeout.identity == IndexIdentity(CLASS_ATTRIBUTE, 501)
    assert (timeout.code_symbol_id, timeout.symbol_kind, timeout.qualified_name,
            timeout.dotted_identity) == (None, "", "", "")
    assert (timeout.name, timeout.owner_code_symbol_id, timeout.attribute.has_default) == (
        "timeout", 1, True)
    # Provenance is its class's file and revision; no line is published for it.
    assert (timeout.location.relative_path, timeout.location.revision,
            timeout.location.start_line) == (control_class.location.relative_path, "9bc9256", None)
    assert (timeout.owner_knowledge, timeout.members_knowledge,
            timeout.relationships_knowledge) == (Knowledge.PRESENT, Knowledge.UNKNOWN,
                                                 Knowledge.UNKNOWN)


def test_no_published_class_attributes_is_unknown_not_none() -> None:
    assert _read(1).class_attributes_knowledge is Knowledge.PRESENT
    assert _read(8).class_attributes_knowledge is Knowledge.UNKNOWN
    # A symbol's own relationships are published: none is confirmed absent.
    assert (_read(1).relationships_knowledge, _read(8).relationships_knowledge) == (
        Knowledge.PRESENT, Knowledge.ABSENT)


def test_a_class_attribute_belongs_only_to_its_own_class() -> None:
    other = _read(8)
    with pytest.raises(ValueError):
        IndexMember.from_class_attribute(other, _read(1).class_attributes[0])


def test_the_canonical_fields_are_frozen() -> None:
    method = _read(2)
    with pytest.raises(FrozenInstanceError):
        method.code_symbol_id = 3  # type: ignore[misc]


def test_it_reads_only_through_control_and_writes_no_sql() -> None:
    source = Path(module.__file__).read_text(encoding="utf-8")
    assert "SELECT" not in source and "execute_sql" not in source and "psycopg" not in source


def test_controls_read_is_the_governed_binding() -> None:
    from rey_lib.control.control import Control

    calls: list[tuple[str, dict]] = []
    control = Control.__new__(Control)
    control._call_rows = lambda name, variables, required=False: (  # type: ignore[method-assign]
        calls.append((name, variables)) or [])
    assert control.index_object(2) is None
    assert calls == [("get_index_object", {"code_symbol_id": 2})]


def test_a_class_states_its_members_dotted_identity_from_ownership_and_qualified_names() -> None:
    """Its module (its own dotted identity less its qualified name) and the member's
    qualified name (#1489): exactly the published dotted identity, never guessed."""
    control_class = _read(1)
    assert [control_class.member_dotted_identity(one) for one in control_class.members] == [
        "rey_lib.control.control.Control.index_object", "rey_lib.control.control.Control.timeout"]


def test_a_dotted_identity_is_refused_for_a_member_of_another_class() -> None:
    with pytest.raises(ValueError):
        _read(8).member_dotted_identity(_read(1).members[0])


def test_a_dotted_identity_is_refused_where_the_module_is_not_established() -> None:
    """A class whose dotted identity does not end with its qualified name names no module."""
    unplaced = IndexClass._from_row({**ROWS[1], "dotted_identity": "rey_lib.control.Elsewhere"})
    with pytest.raises(ValueError):
        unplaced.member_dotted_identity(unplaced.members[0])
