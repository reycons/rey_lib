"""The readings of one Map own how it is read (#1490).

ObjectMap owns the map -- its mapped objects, the one selection, its readings and
which is active; each Reading owns its scope, path, projection, focus, navigation and
screen state, keeps that state while inactive, and refers to the map that owns it.
"""

from __future__ import annotations

import pytest

from rey_lib.errors.error_utils import ConfigError
from rey_lib.inferred_architecture.object_map import (
    FLOW_PROJECTION, OBJECT_PROJECTION, SCHEMA_PROJECTION, ObjectMap,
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
    held = ObjectMap({"kind": "inferred_architecture", "installation": "admin"},
                     OBJECT_PROJECTION, {"flows": []})
    assert held._kept == {}
    assert held._focus == ObjectReading.OPENING
    assert set(held._kept) == {OBJECT_PROJECTION}
    held.focus(reading=FLOW_PROJECTION)
    assert set(held._kept) == {OBJECT_PROJECTION, FLOW_PROJECTION}
    assert held._focus == FlowReading.OPENING


def test_the_schema_readings_screen_state_is_its_own() -> None:
    """Opened and focused state stays the map's and its objects'; the screen the reading's."""
    held = _schema()
    held.focus(opened=["run"])
    assert held._reading.screen == {}
    assert held._focus == {"opened": ["run"]}
    assert held._objects[held._drawn["run"]].map_state.expanded
    assert held._reading.table_context is None and held._reading.column_focus is None


#: The ObjectMap methods a reading may still call by their private names: those of the
#: slices that move them (#1482 C3 D) -- #1491, #1493, #1494. Nothing else of the map's.
_LATER_SLICES = {"_relationship_pills", "_pill_details", "_column_lineage",
                 "_derivation_edges", "_focus_marks", "_focus_details",
                 "_legend", "_view_actions", "_lineage_toggle", "_er_headers",
                 "_opens", "_is_code_object", "_schema_row"}


def test_the_lineage_reads_and_traversal_are_the_schema_readings() -> None:
    """The map keeps no lineage read and no relationship lookup of a reading (#1491)."""
    for moved in ("_mapped_edge", "_member_lineage", "_read_column_focus"):
        assert not hasattr(ObjectMap, moved), moved
    for owned in ("read_column_lineage", "derivation_paths", "column_lineage"):
        assert owned in SchemaReading.__dict__, owned
    assert "_mapped_edge" in ObjectReading.__dict__


def _source(name: str) -> str:
    """One inferred-architecture module's source text."""
    from pathlib import Path

    import rey_lib.inferred_architecture as package
    return (Path(package.__file__).parent / name).read_text()


def test_a_reading_uses_only_the_maps_published_capabilities() -> None:
    """No reading reaches the map's internals (#1482 C3) -- only later slices' methods remain."""
    import re

    reached = set(re.findall(r"self\.map\.(_\w+)", _source("readings.py")))
    assert reached <= _LATER_SLICES, sorted(reached - _LATER_SLICES)


def test_the_map_writes_no_readings_state_outside_the_later_slices() -> None:
    """The map changes no reading's screen or interaction state (#1482 C3); the drawn-id
    registries the later slices' methods still fill are the only exception (D)."""
    import ast

    tree = ast.parse(_source("object_map.py"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ObjectMap")
    writers = set()
    for method in [n for n in cls.body if isinstance(n, ast.FunctionDef)]:
        for node in ast.walk(method):
            targets = (node.targets if isinstance(node, ast.Assign) else
                       [node.target] if isinstance(node, ast.AugAssign) else [])
            calls = ([node.func] if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Attribute)
                     and node.func.attr in ("add", "update", "clear") else [])
            for target in targets + [call.value for call in calls]:
                if ast.unparse(target).startswith("self._reading."):
                    writers.add(method.name)
    assert writers <= {"_relationship_pills", "_column_lineage", "_er_headers"}, sorted(writers)


def test_a_readings_fixed_context_is_the_maps_by_reference() -> None:
    """Subject, Control and schema are handed over when the reading opens, never copied; each
    reading holds only the reads it interprets, the very rows the map read (#1482 V4)."""
    held = _schema(control=object())
    reading = held._reading
    assert reading.subject is held.subject and reading.control is held._control
    assert reading.database is held._database and reading.read == {}
    flows = _with_flows()
    objects, flow = flows._kept[OBJECT_PROJECTION], flows._kept[FLOW_PROJECTION]
    assert set(objects.read) == set(ObjectReading.READS) and set(flow.read) == {"flows"}
    assert all(objects.read[name] is flows._read[name] for name in objects.read)
    assert flow.read["flows"] is flows._read["flows"] and "flow_steps" not in flows._read


def test_each_reading_declares_its_kind_its_reads_and_its_notice() -> None:
    """The reading abstraction owns the projection kinds (#1482 P1); the map's factories read
    exactly what each reading declares it interprets."""
    assert (ObjectReading.KIND, FlowReading.KIND, SchemaReading.KIND) == (
        OBJECT_PROJECTION, FLOW_PROJECTION, SCHEMA_PROJECTION)
    assert ObjectReading.READS == ("claims", "relationships", "placements", "areas", "area_links")
    assert FlowReading.READS == ("flows", "flow_commands", "flow_operations", "flow_requests")
    assert SchemaReading.READS == ()
    assert ObjectReading.NOTHING_PUBLISHED and SchemaReading.NOTHING_PUBLISHED


def test_the_map_calls_no_readings_private_operation() -> None:
    """Encapsulation both ways (#1482 V3): the map uses only a reading's published operations."""
    import re

    reached = set(re.findall(r"self\._reading\.(_\w+)", _source("object_map.py")))
    assert not reached, sorted(reached)


def test_the_map_sets_object_state_only_through_the_objects_operations() -> None:
    """No setattr on a mapped object's state, no private identity, no state field: the map
    reads and sets object state only through the objects' published operations (#1482 D5,
    D6)."""
    from rey_lib.inferred_architecture.object_map import _OBJECT_STATE

    source = _source("object_map.py")
    assert "setattr(" not in source and "._identity()" not in source
    assert "map_state" not in source
    assert all(callable(read) and callable(set_) for read, set_ in _OBJECT_STATE.values())


def test_the_maps_fixed_context_is_given_only_at_construction() -> None:
    """The Control, index installation, provider and both connections are never assigned
    after the map is constructed (#1482 D7), nor a reading's context after it is opened."""
    import ast

    for name, fixed in (("object_map.py", {"_control", "_index_installation",
                                           "_database_provider", "_index_connection",
                                           "_connection", "_layout"}),
                        ("readings.py", {"subject", "control", "read", "database",
                                         "index_installation", "database_provider"})):
        assigned = set()
        for method in ast.walk(ast.parse(_source(name))):
            if not isinstance(method, ast.FunctionDef) or method.name == "__init__":
                continue
            for node in ast.walk(method):
                targets = (node.targets if isinstance(node, ast.Assign) else
                           [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign))
                           else [])
                assigned |= {target.attr for target in targets
                             if isinstance(target, ast.Attribute) and target.attr in fixed}
        assert not assigned, (name, sorted(assigned))


def test_a_moved_selection_is_the_readings_to_answer() -> None:
    """The map asks the reading to answer a moved selection; the reading clears its inspection."""
    held = _with_flows()
    held._reading.edge_inspection = {"id": "x", "evidence": []}
    held.click(None)
    assert held._reading.edge_inspection is None


def test_the_maps_gestures_are_the_active_readings() -> None:
    """A gesture on a node the reading does not hold is refused by that reading."""
    held = _schema()
    with pytest.raises(ConfigError, match="no node"):
        held.double_click("claim:1")
    with pytest.raises(ConfigError, match="no node"):
        held.context_click("claim:1")
    assert held.explain_member("") is None
