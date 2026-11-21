"""The readings of one Map own how it is read (#1490).

ObjectMap owns the map -- its mapped objects, the one selection, its readings and
which is active; each Reading owns its scope, path, projection, focus, navigation and
screen state, keeps that state while inactive, and refers to the map that owns it.
"""

from __future__ import annotations

import pytest

from rey_lib.errors.error_utils import ConfigError
from rey_lib.inferred_architecture.object_map import (
    FLOW_PROJECTION, OBJECT_PROJECTION, SCHEMA_PROJECTION,
)
from rey_lib.inferred_architecture.readings import (
    FlowReading, ObjectReading, ReadingCommon, SchemaReading,
)
from tests.test_object_map import _schema, _with_flows


def test_each_projection_kind_is_one_reading_class() -> None:
    """The map opens the reading of its kind; there is no other dispatch."""
    assert ReadingCommon.of(OBJECT_PROJECTION) is ObjectReading
    assert ReadingCommon.of(FLOW_PROJECTION) is FlowReading
    assert ReadingCommon.of(SCHEMA_PROJECTION) is SchemaReading
    with pytest.raises(ConfigError):
        ReadingCommon.of("nothing")


def test_the_map_owns_its_readings_and_each_refers_to_it() -> None:
    """The active reading is the map's; it refers to that map and holds no selection or objects."""
    held = _schema()
    reading = held._reading
    assert type(reading) is SchemaReading and reading.map is held
    assert held._kept == {SCHEMA_PROJECTION: reading}
    for owned_by_the_map in ("_selected", "_objects", "_drawn", "_sequence"):
        assert not hasattr(reading, owned_by_the_map)
    for moved in ("_project", "_drill", "_holds", "_table_context", "_context_path",
                  "_edge_inspection", "_lineage_ids", "_screen"):
        assert not hasattr(held, moved)


def test_a_reading_keeps_its_own_screen_while_another_is_active() -> None:
    """Switching readings keeps the reading left -- the same instance, its focus and path."""
    held = _with_flows()
    held.focus(level="area", area_id=10)
    held.click("claim:1")
    objects = held._reading
    path = list(objects.context_path)
    held.focus(reading=FLOW_PROJECTION, flow="example")
    assert type(held._reading) is FlowReading and held._reading.map is held
    assert held._selected is None
    held.focus(reading=OBJECT_PROJECTION)
    assert held._reading is objects
    assert held._focus == {"level": "area", "area_id": 10}
    assert objects.context_path == path
    # The selection is the screen's: it did not travel with the readings.
    assert held._selected is None


def test_a_reading_opens_only_when_first_shown() -> None:
    """The flow reading is opened by the map the first time it is active, at its opening."""
    held = _with_flows()
    assert set(held._kept) == {OBJECT_PROJECTION}
    held.focus(reading=FLOW_PROJECTION)
    assert set(held._kept) == {OBJECT_PROJECTION, FLOW_PROJECTION}
    assert held._focus == FlowReading.OPENING


def test_the_schema_readings_screen_state_is_its_own() -> None:
    """Opened and focused state stays the map's and its objects'; the screen the reading's."""
    held = _schema()
    held.focus(opened=["run"])
    assert held._reading.screen == {"opened": None}
    assert held._focus == {"opened": ["run"]}
    assert held._objects[held._drawn["run"]].map_state.expanded
    assert held._reading.table_context is None and held._reading.column_focus is None


def test_the_maps_gestures_are_the_active_readings() -> None:
    """A gesture on a node the reading does not hold is refused by that reading."""
    held = _schema()
    with pytest.raises(ConfigError, match="no node"):
        held.double_click("claim:1")
    with pytest.raises(ConfigError, match="no node"):
        held.context_click("claim:1")
    assert held.explain_member("") is None
