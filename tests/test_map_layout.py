"""One Map's layout is its MapLayout's (#1492, #1482 D4)."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

import rey_lib.inferred_architecture as package
from rey_lib.errors.error_utils import ConfigError
from rey_lib.inferred_architecture.map_layout import MapLayout, MapLayoutScope
from rey_lib.inferred_architecture.object_map import ObjectMap
from tests.test_object_map import _schema


def test_the_scope_owns_what_of_a_focus_is_not_arranged() -> None:
    """The shown neighbours are no part of an arrangement; everything else is kept as
    given, its order too, and its key is the one saved layouts are held by."""
    focus = {"table": "run", "opened": ["run_log", "table:run"], "shown_neighbours": ["db:3"]}
    scope = MapLayoutScope.of("schema", focus)
    assert scope.to_dict() == {"reading": "schema",
                               "focus": {"table": "run", "opened": ["run_log", "table:run"]}}
    assert list(scope.focus) == ["table", "opened"]
    assert scope.key == json.dumps({"reading": "schema", "focus": scope.focus}, sort_keys=True)


def test_a_command_names_its_scope_exactly() -> None:
    """A layout command's scope is taken as it is named; what names none is refused."""
    named = {"reading": "schema", "focus": {"opened": ["run"]}}
    assert MapLayoutScope.given(named).to_dict() == named
    for refused in (None, {"reading": "schema"}, {"reading": "schema", "focus": []}):
        with pytest.raises(ConfigError, match="has not opened"):
            MapLayoutScope.given(refused)


def test_a_map_without_layout_persistence_projects_none_and_refuses_edits() -> None:
    """Absent at construction, nothing is enabled later: no bind, no layout."""
    held = _schema()
    assert "layout" not in held.projection()
    assert not hasattr(ObjectMap, "bind_layout")
    with pytest.raises(ConfigError, match="no layout persistence"):
        held.edit_layout({}, held.layout_scope().to_dict())


def test_the_layout_module_depends_on_no_map_module() -> None:
    """It knows neither the map, its readings nor how anything is drawn (#1492 Q1)."""
    tree = ast.parse((Path(package.__file__).parent / "map_layout.py").read_text())
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imported <= {"__future__", "dataclasses", "typing", "rey_lib.errors.error_utils"}
    assert isinstance(MapLayout, type)
