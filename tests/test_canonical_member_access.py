"""Member access and relationship endpoints through the canonical objects (#1489).

A drawn member row is the context read's display choice; its identity is its class's
canonical owned member. A Python object opens at its canonical location. A
relationship's end is its retained mapped object, which states whether it is a routine.
"""

from __future__ import annotations

from typing import Any

import pytest

from rey_lib.errors.error_utils import AppError
from rey_lib.inferred_architecture.object_map import ObjectMap
from tests.test_table_map_context import _index, _published, _python_context


def _member_map(monkeypatch: pytest.MonkeyPatch,
                published: dict[int, dict[str, Any]]) -> ObjectMap:
    """The #1461 map, Control expanded to its member rows, its symbols as ``published``."""
    held, _ = _index(monkeypatch, _python_context())
    held._control.object_map_column_lineage = lambda *_: {
        "columns": [], "transforms": [], "edges": [], "upstream": [], "downstream": []}
    held._control.index_object = published.get
    held.double_click("table:run")
    held.focus(table="run", hidden_generations=[])
    held.projection()
    held.click("toggle:symbol:10")
    held.projection()
    return held


def _drawn_symbols() -> dict[int, dict[str, Any]]:
    """Each drawn Python node's published symbol, exactly as the drawing names it."""
    nodes = _python_context()[0]["nodes"]
    return {node["identity"]["code_symbol_id"]: _published(node) for node in nodes
            if node["id"].startswith("symbol:")}


def test_a_member_rows_identity_is_its_classs_canonical_member(monkeypatch) -> None:
    """The member's own published line, and its dotted identity from canonical ownership."""
    published = _drawn_symbols()
    published[10]["members"][0]["start_line"] = 44
    held = _member_map(monkeypatch, published)
    assert held.context_click("symbol:11")["focus"] == {"line": 44}
    explained = held.explain_member("symbol:11")
    assert (explained["start_line"], explained["dotted_identity"]) == (
        44, "rey_lib.control.control.Control.ai_instructions")


def test_a_drawn_member_its_class_does_not_own_is_refused(monkeypatch) -> None:
    """A row the canonical class publishes no member for is an error, never the row's word."""
    published = _drawn_symbols()
    published[10]["members"] = [one for one in published[10]["members"]
                                if one["code_symbol_id"] != 12]
    held = _member_map(monkeypatch, published)
    with pytest.raises(AppError):
        held.explain_member("symbol:12")


def test_a_member_row_names_its_member_by_the_published_id(monkeypatch) -> None:
    """The row's code_symbol_id names the member (#1482 C1); a row stating none is refused."""
    held = _member_map(monkeypatch, _drawn_symbols())
    node = next(n for n in held._reading.table_context["nodes"] if n["id"] == "symbol:10")
    row = next(one for one in node["members"] if one["id"] == "symbol:11")
    del row["code_symbol_id"]
    with pytest.raises(AppError, match="code_symbol_id"):
        held.explain_member("symbol:11")


def test_a_python_object_opens_at_its_canonical_location(monkeypatch) -> None:
    """Its published definition line, not the line the drawing carries."""
    published = _drawn_symbols()
    published[20]["start_line"] = 99
    held = _member_map(monkeypatch, published)
    assert held.context_click("symbol:20") == {
        "identity": {"kind": "configured_file", "root": "{apps}",
                     "relative_path": "rey_lib/rey_lib/control/control.py"},
        "focus": {"line": 99}}


def test_a_relationship_end_is_a_routine_by_its_mapped_object(monkeypatch) -> None:
    """A function end is a routine; a table, a Python class and an unheld end are not."""
    held = _member_map(monkeypatch, _drawn_symbols())

    def routine(end: str) -> bool:
        """The held end's own answer (#1545): a node naming no held object is none."""
        return held.holds_object(end) and held.object_named(end).is_routine

    assert routine("db:2")
    assert not routine("table:run")
    assert not routine("symbol:10")
    assert not routine("external:code.installation")
