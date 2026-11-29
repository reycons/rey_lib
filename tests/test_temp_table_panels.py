"""A temporary table is drawn as a table panel (#1476, #1475, from #1469).

#1469 publishes a table a routine creates and the model does not hold as one
object of type ``temp`` in ``pg_temp``, its columns its members. The map's reads
state the panel it is drawn as -- ``table`` -- and the map follows that kind: the
same panel, header, +/-, columns, connections and Map Options as any table,
while its identity keeps its own type. Its columns come from the published
index (the lineage read), as a view's do: it has no catalog row.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from tests.test_object_map_column_lineage import CONTEXT, _Control, _map, _node

STAGED = {"id": "db:8", "kind": "table", "label": "staged",
          "identity": {"schema": "pg_temp", "name": "staged", "object_type": "temp",
                       "signature": ""}}
STAGED_COLUMNS = [
    {"id": "db:81", "schema": "pg_temp", "name": "staged", "object_type": "temp",
     "column": "book_id", "data_type": "", "ordinal": 1},
    {"id": "db:82", "schema": "pg_temp", "name": "staged", "object_type": "temp",
     "column": "all_columns", "data_type": "", "ordinal": 2},
]


def _with_staged(control: _Control) -> None:
    """The context and lineage reads as the regenerated functions answer: the
    function book_total creates the temp table staged."""
    context = deepcopy(CONTEXT)
    context["nodes"].append(STAGED)
    context["edges"].append({"id": "reference:63", "source": "db:4", "target": "db:8",
                             "kind": "derivation_output"})
    control.object_map_table_context = lambda *_: [context]
    lineage = control.object_map_column_lineage

    def read(catalog: str, provider: str, opened: list[tuple[str, str, str]],
             selected: int | None) -> dict[str, Any]:
        answer = lineage(catalog, provider, opened, selected)
        drawn = set(opened)
        return {**answer, "columns": answer["columns"] + [
            c for c in STAGED_COLUMNS if (c["schema"], c["name"], c["object_type"]) in drawn]}

    control.object_map_column_lineage = read


def test_a_temp_table_is_a_table_panel_headed_as_a_table() -> None:
    held, control = _map()
    _with_staged(control)
    held.focus(table="books")

    projected = held.projection()

    # The box states its title and type; the Console map box draws its header (#1646).
    box = next(n for n in projected["nodes"] if n["id"] == "db:8")
    # Its own name, its schema-qualified name on hover (#1654).
    assert (box["title"], box["object_type"]) == ("staged", "table")
    assert box["hint"].split("\n")[0] == "pg_temp.staged"
    # A table's +/-: it opens to its columns -- Columns, never an Estate area's (#1636).
    assert any(one["kind"] == "toggle" and one["action_id"] == "toggle_object_columns"
               for one in box["actions"])
    assert _node(projected, "db:8")["expandable"] is True
    # Its connection is drawn as any table's: from the function that creates it,
    # through that relationship's pill (#1477).
    assert any(e["source"] == "pill:reference:63" and e["target"] == "db:8"
               for e in projected["edges"])


def test_an_expanded_temp_table_shows_its_published_columns() -> None:
    held, control = _map()
    _with_staged(control)
    held.focus(table="books", opened=["db:8"])

    projected = held.projection()

    assert ("pg_temp", "staged", "temp") in control.lineage_calls[-1][0]
    rows = [(n["label"], n["parent"]) for n in projected["nodes"]
            if n["kind"] == "column" and n["parent"] == "db:8"]
    assert rows == [("book_id", "db:8"), ("all_columns", "db:8")]


def test_hiding_tables_hides_a_temp_table_too() -> None:
    held, control = _map()
    _with_staged(control)
    held.focus(table="books", hidden_object_types=["table"])

    projected = held.projection()

    assert "db:8" not in {n["id"] for n in projected["nodes"]}


def test_column_zoom_draws_a_temp_tables_box_as_the_read_states() -> None:
    held, control = _map()
    _with_staged(control)
    held.focus(table="books")
    held.projection()
    member = {"id": "db:81", "member_kind": "column", "name": "book_id", "data_type": "",
              "ordinal": 1, "role": None, "expression": None, "schema": "pg_temp",
              "object": "staged", "object_type": "temp", "kind": "table", "signature": "",
              "object_id": "db:8", "depth": 0, "upstream": False, "downstream": False}
    control.object_map_column_focus = lambda *_: {"nodes": [member], "edges": []}

    held.focus(table="books", column="db:81")
    projected = held.projection()

    box = _node(projected, "db:8")
    assert (box["kind"], box["identity"]["object_type"]) == ("table", "temp")
