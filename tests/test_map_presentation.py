"""One projection's drawing is its MapPresentation's (#1545, #1544 sub-slice 1)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import rey_lib.inferred_architecture as package
from rey_lib.db.database_objects import DatabaseColumn, DatabaseTable
from rey_lib.inferred_architecture.map_presentation import MapPresentation
from rey_lib.inferred_architecture.object_map import ObjectMap
from tests.test_object_map import _schema


def _source(name: str) -> str:
    """One inferred-architecture module's source text."""
    return (Path(package.__file__).parent / name).read_text()


def test_presentation_depends_on_no_reading_and_no_map_module() -> None:
    """readings -> map_presentation, never the reverse (#1544 Q1)."""
    imported = {node.module for node in ast.walk(ast.parse(_source("map_presentation.py")))
                if isinstance(node, ast.ImportFrom)}
    assert not any(str(name).endswith(("readings", "object_map")) for name in imported)


def test_presentation_uses_only_the_maps_published_operations() -> None:
    """No private member of the map is reached from presentation."""
    assert not re.findall(r"self\.map\._\w+", _source("map_presentation.py"))


def test_no_reading_draws() -> None:
    """Every reading's drawing is presentation's (#1546-#1548): no reading builds a details
    row or a highlight, or keeps a chart, row or filter helper of its own."""
    source = _source("readings.py")
    assert '"rows"' not in source and '"highlight"' not in source
    for moved in ("_flow_chart_nodes", "_python_member_rows", "_python_object",
                  "_drop_hidden_objects", "_drop_hidden_connections", "_transform_label",
                  "_column_type", "_FLOW_START"):
        assert moved not in source, moved


def test_presentation_builds_no_semantic_identity_and_readings_no_type_dispatch() -> None:
    """#1551 S1: members name themselves; code objects are named by the reading; no reading
    dispatches on a concrete class or rebuilds a canonical object to answer a fact."""
    presentation, readings = _source("map_presentation.py"), _source("readings.py")
    assert "member_identities" not in presentation and "member_identities" not in readings
    assert "_code_object" not in presentation and "IS_CODE_OBJECT" not in presentation
    assert "isinstance(owner" not in readings and "_object_type_of" not in readings
    assert "IndexedDatabaseObject(**" not in readings


def test_a_drawn_lineage_line_names_its_relationship_and_a_flow_its_members() -> None:
    """Presentation maps a drawn line to the relationship it is and a column flow to the
    members it runs through (#1551 #7) -- identities only, never their facts."""
    from rey_lib.inferred_architecture.map_relationship import Derivation

    steps = (Derivation("reference:1", "db:1", "db:2", "derivation_input"),
             Derivation("reference:2", "db:2", "db:3", "derivation_output"))
    presentation = MapPresentation(None, {})
    drawn = presentation.derivation_edges([(("db:1", "db:2", "db:3"), steps)],
                                          {"db:1": "db:1", "db:3": "db:3"}, set())
    assert list(drawn) == ["column_flow:db:1:db:3"]
    assert presentation.flows == {"column_flow:db:1:db:3": ("db:1", "db:2", "db:3")}
    shown = MapPresentation(None, {})
    shown.derivation_edges([(("db:1", "db:2", "db:3"), steps)],
                           {"db:1": "db:1", "db:3": "db:3"}, {"db:2"})
    assert shown.lines == {"reference:1": ("derivation", "reference:1"),
                           "reference:2": ("derivation", "reference:2")}


def test_the_readings_decide_from_what_presentation_says_it_drew() -> None:
    """#1552 S2: no reading reads presentation's node fields or vocabulary to decide;
    presentation identifies a control, never what it means; one owner per text."""
    readings, presentation = _source("readings.py"), _source("map_presentation.py")
    for drawn_field in ('node.get("expandable")', 'node.get("member"', '_BOX_PARTS',
                        '"Await next request"', 'element.get("table") or element_id'):
        assert drawn_field not in readings, drawn_field
    headers = presentation.split("    def er_headers")[1].split("\n    def ")[0]
    for meaning in ('"hidden_connections"', '"hidden_relationships"', '"shown_neighbours"',
                    '"opened"'):
        assert meaning not in headers, meaning
    assert 'kind == "flow"' not in presentation and "label == _FLOW_AWAIT" not in presentation
    assert 'element.get("table")' not in _source("object_map.py")


def test_the_map_keeps_no_drawing() -> None:
    """ObjectMap coordinates; drawing, marking and details rows are presentation's."""
    for moved in ("_marked", "_legend", "_view_actions", "_lineage_toggle", "_er_headers",
                  "_relationship_pills", "_pill_details", "_column_lineage", "_lineage_marks",
                  "_lineage_details", "_focus_marks", "_focus_details", "_derivation_edges",
                  "_path_segments", "_foreign_key_edges", "_parameter_groups",
                  "_header_object", "_opens", "_is_code_object", "_schema_row",
                  "_opened_identity", "_routine_end"):
        assert not hasattr(ObjectMap, moved), moved


def test_a_boxs_declared_actions_stand_for_their_object() -> None:
    """Presentation returns what each declared action stands for; the reading keeps it and
    a press on it acts on the object (#1544 identity ruling). A box's header is the
    Console map box's own: a press on it is sent as its box (#1646)."""
    # With a Control every table is an ER panel; nothing opened, nothing is read.
    held = _schema(control=object())
    box = next(node for node in held.projection()["nodes"] if node["id"] == "table:run")
    reading = held._reading
    assert [action["id"] for action in box["actions"]] == [
        "toggle:table:run", "links:table:run", "relations:table:run", "neighbours:table:run"]
    assert reading.control_for("toggle:table:run") == ("opened", "table:run")
    assert reading.control_for("links:table:run") == ("hidden_connections", "table:run")
    assert reading.object_for("table:run") == "table:run"


def test_a_table_answers_its_own_column() -> None:
    """The column's owner publishes it (#1545); a column it lacks is none."""
    table = DatabaseTable.__new__(DatabaseTable)
    object.__setattr__(table, "columns", (DatabaseColumn("id", "bigint", False, None, 1),))
    assert table.column("id").type == "bigint" and table.column("none") is None


def test_presentation_renders_the_readings_marks_only() -> None:
    """The reading decides what is highlighted; presentation draws exactly that."""
    nodes, edges = [{"id": "a"}, {"id": "b"}], [{"id": "e"}]
    MapPresentation.render_marks(nodes, edges, {"a": ["focus"]}, {"e": ["first"]})
    assert [one["highlight"] for one in nodes] == [["focus"], []]
    assert edges[0]["highlight"] == ["first"]
