"""The ObjectMap: one live map object, two projections (#1119, #1120).

No database: the five object-map reads and the schema read are stand-ins. What
is proved is the object -- what it reads, how a click or double-click changes it, what each
focused screen projects, and that opening a claim answers the governed subject
and nothing else.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable

import pytest

from rey_lib.content import Content
from rey_lib.errors.error_utils import ConfigError
from rey_lib.inferred_architecture import object_map as module
from rey_lib.inferred_architecture.map_relationship import (
    AreaLink, ArchitectureRelationship, ForeignKeyColumn,
)
from rey_lib.inferred_architecture.readings import FlowReading
from rey_lib.inferred_architecture.object_map import DATA_FLOW_PROJECTION
from rey_lib.inferred_architecture import (
    CLAIM_NODE_TYPE,
    FLOW_PROJECTION,
    OBJECT_PROJECTION,
    SCHEMA_PROJECTION,
    ObjectMap,
)
from tests.schema_objects import schema_objects


def _claim(claim_id: int, name: str, outcome: str | None = "supported") -> dict[str, Any]:
    return {"canonical_object_id": claim_id, "object_key": f"rey_lib:{name}",
            "owner_qualified_name": name, "owner_subject_id": f"rey_lib/{name}.py",
            "evaluation_outcome": outcome, "responsibility": f"{name} things"}


READ: dict[str, Any] = {
    "claims": [_claim(1, "Alpha"), _claim(2, "Beta"), _claim(3, "Gamma", None), _claim(4, "Delta")],
    # 1 -> 2 inside area 10; 1 -> 3 leaves for area 20; 4 is placed nowhere.
    "relationships": [
        {"canonical_object_id": 1, "linked_canonical_object_id": 2, "is_direct": True},
        {"canonical_object_id": 1, "linked_canonical_object_id": 3, "is_direct": False},
        {"canonical_object_id": 4, "linked_canonical_object_id": 2, "is_direct": True},
    ],
    "placements": [
        {"canonical_object_id": 1, "inferred_architecture_area_id": 10},
        {"canonical_object_id": 2, "inferred_architecture_area_id": 10},
        {"canonical_object_id": 3, "inferred_architecture_area_id": 20},
    ],
    "areas": [
        {"inferred_architecture_area_id": 10, "area_key": "core", "area_label": "Core",
         "claim_count": 2, "internal_relationship_count": 1, "crossing_relationship_count": 1,
         "statement": "The core objects.", "sort_order": 0},
        {"inferred_architecture_area_id": 20, "area_key": "edge", "area_label": "Edge",
         "claim_count": 1, "internal_relationship_count": 0, "crossing_relationship_count": 1,
         "statement": "The edge objects.", "sort_order": 10},
        {"inferred_architecture_area_id": 30, "area_key": "empty", "area_label": "Empty",
         "claim_count": 0, "internal_relationship_count": 0, "crossing_relationship_count": 0,
         "statement": "Nothing is placed here.", "sort_order": 20},
    ],
    "area_links": [
        {"from_area_id": 10, "to_area_id": 20, "relationship_count": 1,
         "direct_relationship_count": 0},
    ],
}


def _architecture(**context: Any) -> ObjectMap:
    return ObjectMap({"kind": "inferred_architecture", "installation": "admin"},
                     OBJECT_PROJECTION, {name: [dict(r) for r in rows] for name, rows in READ.items()},
                     **context)


def _ids(items: list[dict[str, Any]]) -> list[str]:
    return [item["id"] for item in items]


def _objects(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The drawn objects -- areas and claims -- without their panels' parts (#1633:
    each is a panel with a header row and its relationship control)."""
    return [node for node in nodes if not node.get("parent")]


# -- reading ------------------------------------------------------------------

def test_the_architecture_map_reads_its_five_reads_through_the_shared_control() -> None:
    """#1360: the five reads are Control's governed get_object_map_* reads, in order."""
    ran: list[str] = []

    class _Control:
        def __getattr__(self, name: str) -> Callable[[], list[dict[str, Any]]]:
            if not name.startswith("object_map_"):
                raise AttributeError(name)
            read = name.removeprefix("object_map_")
            return lambda: ran.append(read) or [dict(row) for row in READ[read]]

    held = ObjectMap.for_architecture("admin", _Control())

    assert held.subject == {"kind": "inferred_architecture", "installation": "admin"}
    # It opens on the code index's structure (#1773); the five reads serve Data Flow's areas.
    assert held.projection_kind == "structure"
    assert ran == ["claims", "relationships", "placements", "areas", "area_links"]
    assert held._read == {name: [dict(r) for r in rows] for name, rows in READ.items()}


def test_the_five_reads_are_the_governed_bindings() -> None:
    """Control.object_map_<name> calls get_object_map_<name>, required, no inputs (#1360)."""
    from unittest.mock import patch

    from rey_lib.control.control import Control

    for name in ("claims", "relationships", "placements", "areas", "area_links"):
        rows = [dict(row) for row in READ[name]]
        with patch.object(Control, "_call_rows", return_value=rows) as called:
            answered = getattr(Control.__new__(Control), f"object_map_{name}")()
        called.assert_called_once_with(f"get_object_map_{name}", {}, required=True)
        assert answered == rows and (not rows or answered[0] is not rows[0])


def test_a_schema_map_reads_the_schema_as_the_database_domains_objects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[Any, ...]] = []
    read_schema = module.DatabaseSchema(connection="rey apps", catalog="rey_apps", schema="control")

    def read(handle: Any, connection: str, catalog: str, schema: str) -> Any:
        asked.append((handle, connection, catalog, schema))
        return read_schema

    monkeypatch.setattr(module.DatabaseSchema, "read", read)
    connection = SimpleNamespace(handle=lambda: "handle", name="rey apps")

    held = ObjectMap.for_schema(connection, "rey_apps", "control",
                                installation="admin", control=object())

    assert asked == [("handle", "rey apps", "rey_apps", "control")]
    # Held as the domain's object (#1441), never its serialization.
    assert held._schema is read_schema
    assert held.subject == {"kind": "database_schema", "connection": "rey apps",
                            "catalog": "rey_apps", "schema": "control"}
    assert held.projection_kind == SCHEMA_PROJECTION


# -- the object projection -----------------------------------------------------

def test_the_map_opens_on_the_estate() -> None:
    projected = _architecture().projection()

    assert projected["focus"] == {"level": "estate"}
    assert _ids(_objects(projected["nodes"])) == ["area:10", "area:20", "area:30"]
    assert [n["role"] for n in _objects(projected["nodes"])] == ["", "", "empty"]
    assert projected["edges"] == [{"id": "link:10:20", "kind": "link", "source": "area:10",
                                   "target": "area:20", "weight": 1, "direct": False,
                                   "highlight": []}]
    assert projected["selected"] is None
    assert projected["path"] == [{"value": "estate", "label": "Estate",
                                  "focus": {"level": "estate"}}]
    assert projected["details"] is None


def test_object_path_retains_the_visited_objects_and_can_retrace_to_root() -> None:
    held = _architecture()
    held.focus(level="area", area_id=10)
    held.double_click("claim:1")
    alpha = held.projection()["path"][-1]["focus"]
    held.double_click("claim:2")
    assert [s["value"] for s in held.projection()["path"]] == [
        "estate", "area:10", "object:1", "object:2"]
    held.focus(**alpha)
    assert [s["value"] for s in held.projection()["path"]] == ["estate", "area:10", "object:1"]
    held.focus(**held.projection()["path"][0]["focus"])
    assert [s["value"] for s in held.projection()["path"]] == ["estate"]


def test_the_area_screen_holds_its_claims_and_their_links() -> None:
    held = _architecture()

    held.focus(level="area", area_id=10)
    projected = held.projection()

    # Entered, its lines to other areas start off (#1633); its own objects' are shown.
    assert projected["focus"] == {"level": "area", "area_id": 10, "hidden_relationships": ["area:20", "claim:4"]}
    assert _ids(projected["edges"]) == ["relationship:1:2"]
    held.focus(level="area", area_id=10, hidden_relationships=[])
    projected = held.projection()
    nodes = {n["id"]: n for n in _objects(projected["nodes"])}
    # Inside: 1 and 2. 1 -> 3 leaves to area 20, drawn as that area; 4 is placed
    # nowhere, so it is drawn as itself, outside.
    assert set(nodes) == {"claim:1", "claim:2", "area:20", "claim:4"}
    assert nodes["area:20"]["role"] == "elsewhere"
    assert nodes["claim:4"]["role"] == "outside"
    assert _ids(projected["edges"]) == [
        "relationship:1:2", "relationship:1:3:area:20", "relationship:4:2:claim:4"]
    # A line to another area ends at that area's boundary row for the object it reaches.
    assert next(e for e in projected["edges"] if e["id"] == "relationship:1:3:area:20")[
        "target"] == "row:claim:3@area:20"
    assert [step["value"] for step in projected["path"]] == ["estate", "area:10"]


def test_every_architecture_line_is_its_held_relationship_ending_at_held_objects() -> None:
    """#1699: each line of the estate and of an area's screen is drawn from the one
    relationship object the map holds for it -- an AreaLink, an ArchitectureRelationship
    -- never from a read row; its ends resolve to the held areas and logical objects
    through ObjectMap.ends; a relationship drawn as two lines is still one object."""
    held = _architecture()
    held.projection()
    link = held.relationship(("area_link", 10, 20))
    assert isinstance(link, AreaLink)
    assert held.ends(link) == (held.object_named("area:10"), held.object_named("area:20"))
    assert [relationship for _, relationship in held._reading.scope()[1]] == [link]

    held.focus(level="area", area_id=10, hidden_relationships=[])
    held.projection()
    lines = held._reading.scope()[1]
    assert all(isinstance(one, ArchitectureRelationship)
               and held.relationship(one.identity) is one for _, one in lines)
    leaving = held.relationship(("architecture_relationship", 1, 3))
    assert held.ends(leaving) == (held.object_named("claim:1"), held.object_named("claim:3"))
    assert [line["id"] for line, one in lines if one is leaving] == ["relationship:1:3:area:20"]
    assert held.relationship(("architecture_relationship", 1, 3)).is_direct is False


def test_double_clicking_a_claim_drills_into_it_with_its_neighbours_and_details() -> None:
    held = _architecture()
    held.focus(level="area", area_id=10)

    assert held.double_click("claim:1") is None
    projected = held.projection()

    assert projected["focus"] == {"level": "object", "claim_id": 1, "area_id": 10}
    roles = {n["id"]: n["role"] for n in _objects(projected["nodes"])}
    assert roles == {"claim:1": "focus", "claim:2": "", "claim:3": ""}
    assert [step["value"] for step in projected["path"]] == ["estate", "area:10", "object:1"]
    assert ["Object", "rey_lib:Alpha"] in projected["details"]["rows"]


# -- interaction (#1099): click selects, double-click drills, right-click opens a claim --

def test_a_first_click_selects_and_the_projection_highlights_its_connections() -> None:
    held = _architecture()
    held.focus(level="area", area_id=10)

    held.focus(level="area", area_id=10, hidden_relationships=[])
    assert held.click("claim:1") is None
    projected = held.projection()

    assert projected["selected"] == "claim:1"
    marks = {n["id"]: n["highlight"] for n in _objects(projected["nodes"])}
    # 1 links to 2 and (through area 20) out; 4 links to 2 -- the second ring.
    assert marks == {"claim:1": ["focus", "first"], "claim:2": ["first"],
                     "area:20": ["first"], "claim:4": ["second"]}
    edges = {e["id"]: e["highlight"] for e in projected["edges"]}
    assert edges == {"relationship:1:2": ["first"], "relationship:1:3:area:20": ["first"],
                     "relationship:4:2:claim:4": ["second"]}


@pytest.mark.parametrize("drill", [[], ["area:10"], ["area:10", "claim:1"]],
                         ids=["from the estate", "from an area", "from the claim itself"])
def test_a_right_click_on_a_claim_identifies_the_same_file_at_any_focus(
    drill: list[str],
) -> None:
    held = _architecture()
    for node in drill:
        held.double_click(node)

    # The File the claim shows (#1218): its owner file beneath the apps root.
    assert held.context_click("claim:1") == {"identity": {
        "kind": "configured_file", "root": "{apps}", "relative_path": "rey_lib/Alpha.py"}}


def test_a_right_click_on_a_held_non_claim_changes_nothing() -> None:
    held = _architecture()
    before = held.projection()

    assert held.context_click("area:10") is None
    assert held.projection() == before


def test_a_click_never_opens_however_often_it_repeats() -> None:
    held = _architecture()
    held.focus(level="area", area_id=10)

    assert held.click("claim:1") is None
    assert held.click("claim:1") is None
    assert held.projection()["selected"] == "claim:1"


def test_a_click_on_another_node_moves_the_selection() -> None:
    held = _architecture()
    held.focus(level="area", area_id=10)
    held.click("claim:1")

    held.click("claim:2")

    assert held.projection()["selected"] == "claim:2"


def test_a_click_on_no_node_clears_the_selection() -> None:
    held = _architecture()
    held.click("area:10")

    assert held.click(None) is None
    assert held.projection()["selected"] is None
    assert held.click("area:10") is None  # selected again, not opened


def test_a_double_click_drills_clears_the_selection_and_never_opens() -> None:
    held = _architecture()
    held.click("claim:1")

    assert held.double_click("claim:1") is None
    assert held.projection()["focus"]["level"] == "object"
    assert held.projection()["selected"] is None
    assert held.double_click("claim:1") is None  # a focused claim is never opened by drilling


@pytest.mark.parametrize("node", ["claim:99", "area:99", "claim:x", "table:run"])
def test_a_click_or_double_click_on_a_node_the_map_does_not_hold_is_refused(node: str) -> None:
    held = _architecture()

    with pytest.raises(ConfigError, match="no node"):
        held.click(node)
    with pytest.raises(ConfigError, match="no node"):
        held.double_click(node)
    with pytest.raises(ConfigError, match="no node"):
        held.context_click(node)
    assert held.projection()["selected"] is None


def test_an_opened_claim_names_only_the_file_never_its_host_or_panel() -> None:
    opened = _architecture().context_click("claim:1")

    assert set(opened) == {"identity"}
    assert not {"application", "operation", "application_command_id", "panel",
                "declaration"} & set(opened["identity"])


def test_a_claim_naming_no_owner_file_is_refused() -> None:
    held = _architecture()
    held._read["claims"][0]["owner_subject_id"] = ""  # noqa: SLF001

    with pytest.raises(ConfigError, match="no owner file"):
        held.context_click("claim:1")


def test_the_map_reads_no_tree_declarations() -> None:
    # A File opening is the hosting application's, not a Tree placement's (#1218).
    assert not {"interacted_declaration", "declared_fact", "NodeTypeActionDataObject"} & set(
        vars(module))


def test_the_map_has_no_separate_record_lookup() -> None:
    assert not hasattr(_architecture(), "record")


def test_the_path_moves_the_focus_back() -> None:
    held = _architecture()
    held.focus(level="area", area_id=10)
    held.double_click("claim:1")

    held.focus(level="estate")

    assert held.projection()["focus"] == {"level": "estate"}


@pytest.mark.parametrize("focus", [
    {"level": "area", "area_id": 99}, {"level": "object", "claim_id": 99}, {"level": "x"},
])
def test_a_focus_on_nothing_the_map_holds_is_refused(focus: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        _architecture().focus(**focus)


# -- the schema projection -------------------------------------------------------

SCHEMA_READ = {"tables": [
    {"identity": {"schema": "control", "name": "run"},
     "columns": [{"name": "run_id", "type": "bigint", "nullable": False, "ordinal": 1},
                 {"name": "note", "type": "text", "nullable": True, "ordinal": 2}],
     "primary_key": {"name": "run_pk", "columns": ["run_id"]},
     "foreign_keys": []},
    {"identity": {"schema": "control", "name": "run_log"},
     "columns": [{"name": "run_id", "type": "bigint", "nullable": False, "ordinal": 1}],
     "primary_key": None,
     "foreign_keys": [
         {"name": "run_log_run_fk", "columns": ["run_id"], "referenced_schema": "control",
          "referenced_table": "run", "referenced_columns": ["run_id"]},
         {"name": "run_log_installation_fk", "columns": ["installation_id"],
          "referenced_schema": "code", "referenced_table": "installation",
          "referenced_columns": ["installation_id"]},
     ]},
]}


def _schema(**context: Any) -> ObjectMap:
    return ObjectMap({"kind": "database_schema", "connection": "rey apps",
                      "catalog": "rey_apps", "schema": "control"},
                     SCHEMA_PROJECTION,
                     schema_objects(SCHEMA_READ, connection="rey apps", catalog="rey_apps",
                                    schema="control"),
                     **context)


def test_a_schema_projects_its_tables_and_foreign_keys_closed() -> None:
    projected = _schema().projection()

    assert projected["projection"] == SCHEMA_PROJECTION
    assert _ids(projected["nodes"]) == ["table:run", "table:run_log", "external:code.installation"]
    assert all(not n.get("columns") for n in projected["nodes"])
    assert [(e["source"], e["target"]) for e in projected["edges"]] == [
        ("table:run_log", "table:run"), ("table:run_log", "external:code.installation")]


def test_a_table_of_another_schema_is_held_and_drawn_as_any_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1668: a map reaches the whole estate -- the table a foreign key reaches in another
    schema is held from that schema's live listing, read once, and drawn as any table: its
    box, its schema-qualified title, its +/- and its controls, which act on it."""
    asked: list[str] = []
    code = schema_objects({"tables": [
        {"identity": {"schema": "code", "name": "installation"},
         "columns": [{"name": "installation_id", "type": "bigint", "nullable": False,
                      "ordinal": 1}],
         "primary_key": None, "foreign_keys": []}]},
        connection="rey apps", catalog="rey_apps", schema="code")

    def read(handle: Any, connection: str, catalog: str, schema: str) -> Any:
        asked.append(schema)
        return code

    monkeypatch.setattr(module.DatabaseSchema, "read", read)
    held = _schema(connection=SimpleNamespace(handle=lambda: "handle", name="rey apps"),
                   control=object())
    first = held.projection()
    held.projection()
    external = next(n for n in first["nodes"] if n["id"] == "external:code.installation")

    assert asked == ["code"]
    assert external["expandable"] is True and external["expanded"] is False
    # Titled by its own name, its schema-qualified name on hover (#1654).
    assert external["title"] == "installation" and external["object_type"] == "table"
    assert external["hint"] == "code.installation"
    assert [a["kind"] for a in external["actions"]] == ["toggle", "links", "relations",
                                                        "neighbours"]
    # Its controls act on it as on any table: its relationship lines hidden, then restored.
    relations = next(a for a in external["actions"] if a["kind"] == "relations")
    held.click(relations["id"])
    hidden = next(n for n in held.projection()["nodes"]
                  if n["id"] == "external:code.installation")
    assert next(a for a in hidden["actions"] if a["kind"] == "relations")["hidden"] is True
    # #1695: its columns are map objects it holds, as any table's are, its node naming them.
    column = held.column_at("code", "installation", "installation_id")
    assert column is not None and column.owner == ("code", "installation", "table", "")
    assert held.name_member("db:9", column.owner, "installation_id") is True
    assert held.object_named("db:9") is column


def test_the_whole_views_actions_act_on_another_schemas_held_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1707: the whole view's Show all columns, Column connections and Header connections
    -- each the focus the projection declares -- are accepted when a foreign key reaches
    another schema's held table, and act on it as on the schema's own tables."""
    code = schema_objects({"tables": [
        {"identity": {"schema": "code", "name": "installation"},
         "columns": [{"name": "installation_id", "type": "bigint", "nullable": False,
                      "ordinal": 1}],
         "primary_key": None, "foreign_keys": []}]},
        connection="rey apps", catalog="rey_apps", schema="code")
    monkeypatch.setattr(module.DatabaseSchema, "read", lambda *args: code)

    class _Control:
        def object_map_column_lineage(self, *args: Any) -> dict[str, Any]:
            return {"columns": [], "transforms": [], "edges": [], "upstream": [],
                    "downstream": []}

    held = _schema(connection=SimpleNamespace(handle=lambda: "handle", name="rey apps"),
                   control=_Control())
    external = "external:code.installation"

    def declared(on: str) -> dict[str, Any]:
        return next(a["command"]["focus"] for a in held.projection()["actions"]
                    if a.get("role", {}).get("on") == on)

    held.focus(**declared("opened"))
    assert external in held.flagged("opened")
    assert next(n for n in held.projection()["nodes"] if n["id"] == external)["expanded"]
    for on in ("hidden_connections", "hidden_relationships"):
        held.focus(**declared(on))
        assert external in held.flagged(on) and "table:run" in held.flagged(on)


def test_a_key_into_another_schema_has_its_column_pairs_held_and_drawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1716: a foreign key that reaches another schema's held table has its column pairs
    held by the reading, whatever is expanded; opened, each pair is drawn from the held
    relationship to the other schema's table -- at its box here, the read stating no
    column rows."""
    code = schema_objects({"tables": [
        {"identity": {"schema": "code", "name": "installation"},
         "columns": [{"name": "installation_id", "type": "bigint", "nullable": False,
                      "ordinal": 1}],
         "primary_key": None, "foreign_keys": []}]},
        connection="rey apps", catalog="rey_apps", schema="code")
    monkeypatch.setattr(module.DatabaseSchema, "read", lambda *args: code)

    class _Control:
        def object_map_column_lineage(self, *args: Any) -> dict[str, Any]:
            return {"columns": [], "transforms": [], "edges": [], "upstream": [],
                    "downstream": []}

    held = _schema(connection=SimpleNamespace(handle=lambda: "handle", name="rey apps"),
                   control=_Control())
    external = "external:code.installation"
    held.projection()
    # Held before anything is opened: the object model is not the display's.
    column = held.column_at("code", "installation", "installation_id")
    assert column is not None
    pairs = held.relationships_of(column, ForeignKeyColumn.KIND)
    assert [(p.key.name, p.column, p.referenced_column) for p in pairs] == [
        ("run_log_installation_fk", "installation_id", "installation_id")]

    opened = next(a["command"]["focus"] for a in held.projection()["actions"]
                  if a.get("role", {}).get("on") == "opened")
    held.focus(**opened)
    projected = held.projection()
    line = next(e for e in projected["edges"]
                if e["id"] == "fk_column:table:run_log:run_log_installation_fk:1:0")
    assert (line["from"], line["to"]) == ("table:run_log", external)
    assert (line["constraint"], line["columns"], line["referenced_columns"]) == (
        "run_log_installation_fk", ["installation_id"], ["installation_id"])
    # Still the one pair the map holds once drawn.
    assert held.relationships_of(column, ForeignKeyColumn.KIND) == pairs


def test_a_map_with_no_live_connection_draws_another_schemas_table_as_its_reference() -> None:
    """#1668: with no live connection there is no listing to read the other schema from;
    the table a foreign key reaches is drawn as the reference the key states."""
    external = next(n for n in _schema().projection()["nodes"]
                    if n["id"] == "external:code.installation")

    assert external == {"id": "external:code.installation", "kind": "external",
                        "label": "code.installation", "highlight": []}


def test_schema_focus_opens_a_table_to_its_columns_and_closes_it() -> None:
    held = _schema()

    held.focus(opened=["run"])
    run = next(n for n in held.projection()["nodes"] if n["id"] == "table:run")
    assert run["columns"] == [
        {"name": "run_id", "type": "bigint", "nullable": False, "primary_key": True},
        {"name": "note", "type": "text", "nullable": True, "primary_key": False}]

    held.focus(opened=[])
    assert held.projection()["focus"] == {"opened": []}


def test_a_schema_map_has_no_claims_to_open() -> None:
    with pytest.raises(ConfigError, match="no node"):
        _schema().context_click("claim:1")


def test_trigger_opening_keeps_the_parent_from_its_indexed_relation() -> None:
    from rey_lib.db.database_objects import DatabaseObjectListing

    held = _schema()
    held._reading.screen = {"node": "db:trigger"}
    held._reading.table_context = {"nodes": [
        {"id": "db:trigger", "kind": "code", "identity": {
            "schema": "code", "name": "refuse_change", "object_type": "trigger", "signature": ""}},
        {"id": "db:parent", "kind": "table", "identity": {
            "schema": "code", "name": "generation", "object_type": "table", "signature": ""}},
    ], "edges": [{"id": "reference:owns", "source": "db:trigger", "target": "db:parent",
                  "kind": "trigger"}]}
    opened = held.context_click("db:trigger")["identity"]
    assert opened == {"kind": "database_object", "subject_kind": "triggers",
                      "connection": "rey apps", "catalog": "rey_apps", "schema": "code",
                      "name": "refuse_change", "table": "generation"}
    owner = DatabaseObjectListing.object_type(opened["subject_kind"])
    identified = owner.identify(**{k: v for k, v in opened.items() if k not in ("kind", "subject_kind")})
    assert identified.table.name == "generation"
    assert identified.table.schema == "code"
    held._reading.table_context["edges"] = []
    with pytest.raises(module.AppError, match="parent table"):
        held.context_click("db:trigger")


@pytest.mark.parametrize("held, screen", [(_architecture, "object"), (_schema, "schema")])
def test_a_map_states_no_presentation_and_carries_its_own_subject_and_screen(
    held: Callable[[], ObjectMap], screen: str,
) -> None:
    """#1215: presentation is the governed subject's; the map's screen is its own state."""
    held_map = held()
    projected = held_map.projection()

    assert "panel_type" not in projected
    assert not hasattr(ObjectMap, "PANEL_TYPE")
    assert projected["projection"] == screen
    assert projected["subject"] == held_map.subject


def test_a_schema_map_selects_a_table_and_never_opens() -> None:
    held = _schema()

    assert held.click("table:run") is None
    projected = held.projection()
    assert projected["selected"] == "table:run"
    assert {n["id"]: n["highlight"] for n in projected["nodes"]}["table:run_log"] == ["first"]


def test_object_map_projects_its_legend_at_every_focus():
    obj = _architecture()
    legend = obj.projection()["legend"]
    assert {entry["label"] for entry in legend} >= {
        "Architecture area", "Object — supported", "Second-order links",
    }
    obj.double_click("area:10")
    assert obj.projection()["legend"] == legend
    obj.double_click("claim:1")
    assert obj.projection()["legend"] == legend


# -- inspect (#1199 S4): the live map's own semantic state, for the focused scope --

#: What inspect may never carry: presentation, or the mapped things' own figures.
_NOT_MAP_STATE = {"panel_type", "legend", "highlight", "details", "nodes", "edges",
                  "projection", "outcome", "claim_count", "internal_relationship_count",
                  "crossing_relationship_count", "weight", "direct", "columns",
                  "referenced_columns"}


def _keys(value: Any) -> set[str]:
    """Every key anywhere inside ``value``."""
    if isinstance(value, dict):
        return set(value) | set().union(*(_keys(one) for one in value.values()))
    if isinstance(value, list):
        return set().union(*(_keys(one) for one in value)) if value else set()
    return set()


def test_inspect_states_the_map_its_focus_and_the_estate_as_map_identities() -> None:
    assert _architecture().inspect() == {
        "subject": {"kind": "inferred_architecture", "installation": "admin"},
        "map": OBJECT_PROJECTION,
        "focus": {"level": "estate"},
        "path": [{"value": "estate", "label": "Estate"}],
        "selected": None,
        "elements": [
            {"id": "area:10", "kind": "area", "area_id": 10, "label": "Core", "role": ""},
            {"id": "area:20", "kind": "area", "area_id": 20, "label": "Edge", "role": ""},
            {"id": "area:30", "kind": "area", "area_id": 30, "label": "Empty", "role": "empty"},
        ],
        "relations": [{"id": "link:10:20", "kind": "link", "source": "area:10",
                       "target": "area:20"}],
    }


def test_inspect_follows_the_live_focus_and_carries_no_presentation_or_source_figures() -> None:
    held = _architecture()
    held.focus(level="area", area_id=10)
    area = held.inspect()
    held.double_click("claim:1")
    claim = held.inspect()

    assert area["focus"] == {"level": "area", "area_id": 10, "hidden_relationships": ["area:20", "claim:4"]}
    assert {e["id"]: e["role"] for e in area["elements"]} == {
        "claim:1": "", "claim:2": "", "area:20": "elsewhere", "claim:4": "outside"}
    assert [r["id"] for r in area["relations"]] == [
        "relationship:1:2", "relationship:1:3:area:20", "relationship:4:2:claim:4"]
    assert claim["path"] == [{"value": "estate", "label": "Estate"},
                             {"value": "area:10", "label": "Core"},
                             {"value": "object:1", "label": "Alpha"}]
    assert {e["id"]: e["role"] for e in claim["elements"]} == {
        "claim:1": "focus", "claim:2": "", "claim:3": ""}
    assert not (_keys(area) | _keys(claim)) & _NOT_MAP_STATE


def test_inspect_reports_the_selection_under_the_maps_own_rule() -> None:
    held = _architecture()
    held.click("area:10")
    assert held.inspect()["selected"] == "area:10"

    # A drill clears the selection; the next inspection says so.
    held.focus(level="area", area_id=10)
    assert held.inspect()["selected"] is None


def test_inspect_moves_nothing() -> None:
    held = _architecture()
    held.click("area:10")
    before = held.projection()

    held.inspect()

    assert held.projection() == before


def test_inspect_of_a_schema_relates_its_tables_and_never_carries_their_columns() -> None:
    held = _schema()
    held.focus(opened=["run"])
    inspected = held.inspect()

    assert inspected["map"] == SCHEMA_PROJECTION
    assert inspected["focus"] == {"opened": ["run"]}
    assert inspected["path"] == [{"value": "schema", "label": "control"}]
    assert inspected["elements"] == [
        {"id": "table:run", "kind": "table", "table": "run", "label": "run"},
        {"id": "table:run_log", "kind": "table", "table": "run_log", "label": "run_log"},
        {"id": "external:code.installation", "kind": "external", "label": "code.installation"},
    ]
    assert [(r["source"], r["target"]) for r in inspected["relations"]] == [
        ("table:run_log", "table:run"), ("table:run_log", "external:code.installation")]
    assert not _keys(inspected) & _NOT_MAP_STATE


# -- the flow reading (#1304): one object, two readings; a flow is read from the index --

def _flow_rows(symbol_id=100):
    base = {"code_symbol_id": symbol_id, "repository_key": "example",
            "relative_path": "example/main.py", "qualified_name": "run",
            "dotted_identity": "example.main.run", "source_line": 10, "source_column": 4,
            "end_line": 10, "end_column": 20, "coverage_status": "partial",
            "coverage_reason": "context-manager exit/suppression",
            "target_code_symbol_id": None, "target_identity": None,
            "resolution": None, "is_resolved": None, "code_edge_id": None,
            "parameter_names": ["arg"], "symbol_name":"run", "symbol_kind":"function",
            "callee_reference":"next_task", "target_symbol_kind":"function",
            "target_symbol_name":"next_task", "target_label":"Perform next task."}
    return [
        {**base,"node_key":"entry","kind":"entry","text":"run","to_key":"test","transition_kind":"next"},
        {**base,"node_key":"test","kind":"condition","text":"flag","end_column":8,"to_key":"call","transition_kind":"true"},
        {**base,"node_key":"test","kind":"condition","text":"flag","end_column":8,"to_key":"exit","transition_kind":"false"},
        {**base,"node_key":"call","kind":"call","text":"next_task(arg)","to_key":"exit","transition_kind":"next",
         "target_code_symbol_id":200,"target_identity":"other.next_task","resolution":"semantic_binding","code_edge_id":42},
        {**base,"node_key":"exit","kind":"exit","text":"end","to_key":None,"transition_kind":None},
    ]


def _flow_reading(held: ObjectMap) -> FlowReading:
    """The map's flow reading, opened through the map with the active reading kept: its
    flow steps are its own (#1482 C3), which a test supplies instead of a Control."""
    if FLOW_PROJECTION not in held._kept:
        active = held.projection_kind
        held.focus(reading=FLOW_PROJECTION)
        held.focus(reading=active)
    return held._kept[FLOW_PROJECTION]


def _with_flows(*, reads: dict[str, Any] | None = None, **context: Any):
    # The map's reads are its construction input (#1482 D7): a test gives its own here.
    read={**READ,"flows":[{"flow_key":"example","label":"main","entry_repository_key":"example",
                          "entry_code_symbol_id":100,"entry_identity":"example.main.run"},
                         {"flow_key":"missing","label":"main.py","entry_repository_key":"missing",
                          "entry_code_symbol_id":None,"entry_identity":"main.py"}],
          **(reads or {})}
    held = ObjectMap({"kind":"inferred_architecture","installation":"admin"},OBJECT_PROJECTION,read,
                     **context)
    _flow_reading(held).flow_steps = _flow_rows()
    return held


def test_application_without_input_evidence_never_falls_back_to_whole_main():
    held=_with_flows();held.focus(reading="flow")
    assert [n["id"] for n in held.projection()["nodes"]]==["application:example","application:missing"]
    held.double_click("application:example")
    projection = held.projection()
    assert projection["nodes"][0]["kind"] == "boundary"
    assert "CLI commands or requests" in projection["nodes"][0]["label"]
    assert projection["edges"] == []


def test_an_application_is_its_held_map_object() -> None:
    """#1703: each application on the Flow Charts overview is one held MapApplication --
    identified by its published repository key, holding its entry flows' keys -- its node
    named to it; its details are what it states; a right-click opens nothing and a
    double-click drills into it, as before."""
    from rey_lib.inferred_architecture.map_objects import MapApplication

    held = _with_flows(reads={"flows": [
        {"flow_key": "example", "label": "main", "entry_repository_key": "example",
         "entry_code_symbol_id": 100, "entry_identity": "example.main.run"},
        {"flow_key": "worker", "label": "worker", "entry_repository_key": "example",
         "entry_code_symbol_id": 101, "entry_identity": "example.worker.run"},
        {"flow_key": "missing", "label": "main.py", "entry_repository_key": "missing",
         "entry_code_symbol_id": None, "entry_identity": "main.py"}]})
    held.focus(reading="flow")
    projected = held.projection()

    assert [n["id"] for n in projected["nodes"]] == ["application:example", "application:missing"]
    example = held.object_named("application:example")
    assert type(example) is MapApplication
    assert example.map_identity == ("flow_application", "example")
    assert example.flow_keys == ("example", "worker")
    held.projection()
    assert held.object_named("application:example") is example
    held.click("application:example")
    assert held.projection()["details"] == {"rows": [["Application / entry", "example"]]}
    assert held.context_click("application:example") is None
    held.double_click("application:example")
    assert held.current_focus["application"] == "example"


def test_application_overview_lists_cli_and_requests_without_main():
    held = _with_flows(reads={'flow_commands': [
        {"application_name":"example", "application_command_id":7,
        "command_name":"run", "description":"CLI run", "code_symbol_id":100,
        "node_key":"test"}],
        'flow_requests': [
        {"application_name":"example", "application_request_id":"100:run",
        "request_name":"run", "description":"Requested run", "code_symbol_id":100,
        "node_key":"test"}]})
    held.focus(reading="flow", application="example")
    assert {n["label"] for n in held.projection()["nodes"]} == {"CLI: run", "Request: run"}
    held.double_click("request:100:run")
    projection = held.projection()
    assert projection["focus"] == {"flow":"example", "request_id":"100:run"}
    assert not any(e["source"] == "control:100:test" and e["label"] == "false"
                   for e in projection["edges"])
    assert projection["path"][-1]["label"] == "run"


def test_cli_dictionary_binding_enters_handler_without_a_true_guard():
    held = _with_flows(reads={'flow_commands': [
        {"application_name":"example", "application_command_id":7,
        "command_name":"run", "description":"CLI run", "code_symbol_id":100, "node_key":"entry"}]})
    held.focus(reading="flow", flow="example", command_id=7, detail=True)
    assert {n["id"] for n in held.projection()["nodes"]} == {
        "control:100:entry", "control:100:test", "control:100:call", "control:100:exit"}


def test_one_request_stops_at_next_receive_and_excludes_sibling_dispatch():
    held = _with_flows(reads={'flow_requests': [
        {"application_name":"example", "application_request_id":"100:run",
        "request_name":"run", "code_symbol_id":100,"node_key":"test"}]})
    base = _flow_rows()[0]
    _flow_reading(held).flow_steps = [
        {**base,"node_key":"loop","kind":"loop","source_line":1,"end_line":30,"to_key":"test","transition_kind":"body"},
        {**base,"node_key":"test","kind":"condition","text":"name == 'run'","to_key":"run","transition_kind":"true"},
        {**base,"node_key":"test","kind":"condition","text":"name == 'run'","to_key":"other","transition_kind":"false"},
        {**base,"node_key":"run","kind":"call","to_key":"loop","transition_kind":"next"},
        {**base,"node_key":"other","kind":"call","to_key":"loop","transition_kind":"next"}]
    held.focus(reading="flow", flow="example", request_id="100:run", detail=True)
    assert {n["id"] for n in held.projection()["nodes"]} == {"control:100:test", "control:100:run"}
    assert len(held.projection()["edges"]) == 1


def test_step_inspection_exposes_actual_code_source_and_coverage():
    held=_with_flows();held.focus(reading="flow",flow="example",detail=True)
    held.click("control:100:call")
    rows=held.projection()["details"]["rows"]
    # Its code is Content in its file's own language (#1577): File.language of main.py.
    assert ["Code",Content("Code","next_task(arg)","python").projection()["content"]] in rows
    assert ["Call target","other.next_task"] in rows
    assert ["File","example/main.py"] in rows
    assert ["Line",10] in rows
    assert ["Coverage","partial"] in rows
    assert held.context_click("control:100:call")=={"identity":{
        "kind":"configured_file","root":"{apps}","relative_path":"example/example/main.py"}, "focus":{"line":10}}


def test_transition_inspection_reports_indexed_branch_not_fabricated_call_order():
    held=_with_flows();held.focus(reading="flow",flow="example",detail=True)
    edge=next(e for e in held.projection()["edges"] if e["label"]=="false")
    held.double_click(edge["id"])
    assert ["Transition","false"] in held.projection()["details"]["rows"]
    assert held.projection()["focus"]=={"flow":"example","detail":True}


def test_drill_enters_exact_resolved_callee_and_breadcrumb_returns(monkeypatch):
    calls=[]
    class Control:  # the shared Control's governed flow-steps read (#1360)
        def object_map_flow_steps(self,symbol_id):
            calls.append(symbol_id)
            return _flow_rows(symbol_id)
    held=_with_flows(control=Control())
    held.focus(reading="flow",flow="example")
    held.double_click("control:100:call")
    focus = held.projection()["focus"]
    assert {k: v for k, v in focus.items() if k != "call_site"} == {"flow":"example","symbol":200}
    assert focus["call_site"]["caller_symbol_id"] == 100
    assert focus["call_site"]["code_edge_id"] == 42
    assert focus["call_site"]["continuations"] == [{"node_key":"exit","kind":"next"}]
    held.focus(**held.projection()["path"][-2]["focus"])
    assert calls==[100,200,100]
    assert held.projection()["focus"]=={"flow":"example"}


def test_missing_evidence_is_a_boundary_not_a_fallback_call_graph():
    held=_with_flows();_flow_reading(held).flow_steps=[]
    held.focus(reading="flow",flow="example")
    assert held.projection()["nodes"][0]["kind"]=="boundary"
    assert held.projection()["edges"]==[]
    held.focus(flow="missing")
    assert held.projection()["nodes"][0]["kind"]=="boundary"


def test_unknown_call_refuses_drilling_but_keeps_source_inspectable():
    held=_with_flows()
    _flow_reading(held).flow_steps[3]["target_code_symbol_id"]=None
    held.focus(reading="flow",flow="example")
    with pytest.raises(module.AppError,match="does not resolve"):
        held.double_click("control:100:call")
    assert held.context_click("control:100:call")["identity"]["kind"]=="configured_file"


def test_switching_readings_retains_same_map_and_its_flow_path():
    held=_with_flows();held.focus(reading="flow",flow="example")
    held.focus(reading="object")
    held.focus(reading="flow")
    assert held.projection()["focus"]=={"flow":"example"}
    assert held.projection()["readings"]==[OBJECT_PROJECTION,DATA_FLOW_PROJECTION,FLOW_PROJECTION]


def test_failed_flow_read_keeps_previous_focus(monkeypatch):
    class Control:  # the flow's own steps are read; the drilled callee's read is refused
        def object_map_flow_steps(self,symbol_id):
            if symbol_id == 200: raise module.AppError("read refused")
            return _flow_rows(symbol_id)
    held=_with_flows(control=Control())
    held.focus(reading="flow",flow="example")
    before=held.projection()
    with pytest.raises(module.AppError,match="read refused"):
        held.double_click("control:100:call")
    assert held.projection()["focus"]==before["focus"]
    assert held.projection()["nodes"]==before["nodes"]


def test_command_and_workflow_declarations_are_discovered_without_name_inference():
    held = _with_flows(reads={'flow_commands': [
        {"application_name":"example", "application_command_id":7,
        "command_name":"serve", "description":"Serve the application", "ordinal":1,
        "code_symbol_id":100,"node_key":"test"}], 'flow_operations': [
        {"application_name":"example", "application_operation_id":8,
        "operation_name":"serve", "description":"Workflow declaration", "ordinal":1}]})
    held.focus(reading="flow", application="example")
    nodes = {n["id"]:n for n in held.projection()["nodes"]}
    assert nodes["command:7"]["role"] == ""
    assert nodes["operation:8"]["role"] == "unresolved"
    # Equal names never make the workflow declaration an implementation edge.
    held.double_click("operation:8")
    assert held.projection()["nodes"][0]["kind"] == "boundary"
    assert held.projection()["edges"] == []
    held.focus(application="example")
    held.double_click("command:7")
    p = held.projection()
    assert p["focus"] == {"flow":"example", "command_id":7}
    assert {n["id"] for n in p["nodes"]} == {"control:100:test","control:100:call","control:100:exit"}
    assert not any(e["source"] == "control:100:test" and e["label"] == "false" for e in p["edges"])


def test_call_sites_to_same_callee_remain_distinct_with_their_return_paths(monkeypatch):
    first = dict(_flow_rows()[3])
    first.update(node_key="first",to_key="second")
    second = {**first,"node_key":"second","to_key":"exit","code_edge_id":43,"source_line":11,"end_line":11}
    caller = [_flow_rows()[0] | {"to_key":"first"},first,second,_flow_rows()[-1]]
    class Control:
        def object_map_flow_steps(self, symbol_id):
            return caller if symbol_id == 100 else _flow_rows(200)
    held = _with_flows(control=Control())
    _flow_reading(held).flow_steps = caller
    held.focus(reading="flow",flow="example")
    held.double_click("control:100:first")
    first_focus = held.projection()["focus"]
    first_path = held.projection()["path"][-1]["value"]
    held.focus(flow="example")
    held.double_click("control:100:second")
    assert held.projection()["path"][-1]["value"] != first_path
    assert first_focus["call_site"]["continuations"] == [{"node_key":"second","kind":"next"}]
    assert held.projection()["focus"]["call_site"]["continuations"] == [{"node_key":"exit","kind":"next"}]


def test_object_interactions_are_the_overview_and_cfg_is_explicit_detail():
    held = _with_flows()
    base = {**_flow_rows()[0], "parameter_names":["source","transform","target"],
            "parameter_annotations":["Source","Transform","Target"]}
    rows = [{**base,"node_key":"entry","kind":"entry","text":"Execute one load", "to_key":"source","transition_kind":"next"}]
    for index,(owner,after) in enumerate((("Source","transform"),("Transform","target"),("Target","exit")),1):
        rows.append({**base,"node_key":owner.lower(),"kind":"call","text":owner.lower()+".resolve(ctx)",
            "source_line":10+index,"end_line":10+index,"target_symbol_kind":"method",
            "callee_reference":owner.lower()+".resolve", "target_symbol_name":"resolve",
            "target_owner_name":owner,"target_label":owner+".resolve", "target_code_symbol_id":200+index,
            "to_key":after,"transition_kind":"next"})
    rows.append({**base,"node_key":"exit","kind":"exit","to_key":None,"transition_kind":None})
    _flow_reading(held).flow_steps = rows
    held.focus(reading="flow",flow="example")
    projection=held.projection()
    # On the process route (#1453) each step carries its input's label and stands
    # on its own: the input groups are not drawn there.
    assert [n["label"] for n in projection["nodes"] if n["kind"]=="activity"] == [
        "source: Source\nSource.resolve", "transform: Transform\nTransform.resolve",
        "target: Target\nTarget.resolve"]
    assert len(projection["edges"])==4
    assert not any(n["kind"]=="participant" or n.get("parent") for n in projection["nodes"])
    held.double_click("control:100:entry")
    assert held.projection()["focus"]["detail"] is True
    assert {n["kind"] for n in held.projection()["nodes"]}=={"entry","call","exit"}


def test_activity_overview_does_not_show_unreachable_code_or_exception_spaghetti():
    held=_with_flows()
    base=_flow_rows()[0]
    _flow_reading(held).flow_steps=_flow_rows()+[
        {**base,"node_key":"dead","kind":"call","text":"never_reached()","to_key":"exit","transition_kind":"next","target_code_symbol_id":999},
        {**base,"node_key":"call","kind":"call","text":"next_task(arg)","to_key":"error","transition_kind":"exception","target_code_symbol_id":200},
        {**base,"node_key":"error","kind":"exception_exit","to_key":None,"transition_kind":None}]
    held.focus(reading="flow",flow="example")
    projection=held.projection()
    assert not any(n["id"].endswith(":dead") or n["kind"]=="exception_exit" for n in projection["nodes"])
    assert all(projection["process"]["edges"][e["id"]] == "failure"
               for e in projection["edges"] if e["label"] == "exception")
    held.click("control:100:entry")
    assert dict(held.projection()["details"]["rows"])["Indexed failure transitions"]==1


def test_activity_arrows_keep_actual_condition_witnesses_and_partial_boundaries():
    held=_with_flows()
    base=_flow_rows()[0]
    _flow_reading(held).flow_steps=_flow_rows()+[
        {**base,"node_key":"entry","kind":"entry","to_key":"gap","transition_kind":"next"},
        {**base,"node_key":"gap","kind":"boundary","text":"unsupported comprehension","source_column":0,"end_column":1,"to_key":"test","transition_kind":"unknown"}]
    # Replace the old entry edge: no alternative bypass is fabricated.
    _flow_reading(held).flow_steps=[r for r in _flow_reading(held).flow_steps
                                    if not(r["node_key"]=="entry" and r["to_key"]=="test")]
    held.focus(reading="flow",flow="example")
    projection=held.projection()
    assert not any(n["kind"] in ("boundary","code_section") for n in projection["nodes"])
    assert any(n["kind"] == "condition" and n["label"] == "flag" for n in projection["nodes"])
    to_call=next(e for e in projection["edges"] if e["target"]=="control:100:call")
    assert to_call["label"]=="true"
    partial=next(e for e in projection["edges"] if e["target"]=="control:100:test")
    assert partial["label"]=="partial"
    held.click(partial["id"])
    witness=dict(held.projection()["details"]["rows"])["Indexed transitions"]
    assert any(r["transition_kind"]=="unknown" for r in witness)
    assert {e["label"] for e in projection["edges"] if e["source"]=="control:100:test"} == {"true","false"}


def test_missing_function_coverage_remains_an_explicit_boundary_in_the_overview():
    held=_with_flows()
    _flow_reading(held).flow_steps=[{**_flow_rows()[0],"node_key":None,"kind":None,
                              "to_key":None,"coverage_status":None}]
    held.focus(reading="flow",flow="example")
    assert held.projection()["nodes"][0]["kind"]=="boundary"
    assert "not published" in held.projection()["nodes"][0]["label"]


def test_operation_uses_registered_index_binding_and_reads_exact_callable(monkeypatch):
    reads = []
    class Control:
        def object_map_flow_steps(self, symbol_id):
            reads.append({"symbol_id": symbol_id})
            return _flow_rows(200)
    held = _with_flows(control=Control(), reads={'flow_operations': [
        {"application_name":"example", "application_operation_id":8,
        "operation_name":"export", "description":"Export database DDL", "ordinal":1,
        "code_symbol_id":200}]})
    held.focus(reading="flow", application="example")
    held.double_click("operation:8")
    projection = held.projection()
    assert reads == [{"symbol_id":200}]
    assert any(n["id"] == "control:200:entry" for n in projection["nodes"])
    assert not any(n["kind"] == "boundary" for n in projection["nodes"])
    assert projection["path"][-1]["label"] == "export"


def test_overview_retains_construction_decision_and_explicit_refusal():
    held = _with_flows()
    base = _flow_rows()[0]
    _flow_reading(held).flow_steps = [
        {**base,"node_key":"entry","kind":"entry","text":"Export","to_key":"create","transition_kind":"next"},
        {**base,"node_key":"create","kind":"call","text":"Request()","callee_reference":"Request", "source_line":9,"end_line":9,
         "target_symbol_kind":"class","target_symbol_name":"Request","target_identity":"domain.Request",
         "target_code_symbol_id":201,"to_key":"test","transition_kind":"next"},
        {**base,"node_key":"test","kind":"condition","text":"not selected","to_key":"refuse","transition_kind":"true"},
        {**base,"node_key":"test","kind":"condition","text":"not selected","to_key":"exit","transition_kind":"false"},
        {**base,"node_key":"refuse","kind":"raise","text":"raise AppError('No selection')","to_key":"error","transition_kind":"exception"},
        {**base,"node_key":"error","kind":"exception_exit","to_key":None,"transition_kind":None},
        {**base,"node_key":"exit","kind":"exit","to_key":None,"transition_kind":None}]
    held.focus(reading="flow", flow="example")
    projection = held.projection()
    labels = {n["id"]:n["label"] for n in projection["nodes"]}
    assert labels["control:100:create"] == "Create domain.Request"
    # A refusal on the process route is named so (#1453); its code stays in its details.
    assert labels["control:100:refuse"] == "Refused"
    held.click("control:100:refuse")
    assert ["Code", Content("Code", "raise AppError('No selection')", "python")
            .projection()["content"]] in held.projection()["details"]["rows"]
    assert labels["control:100:error"] == "Failed / refused"
    assert {(e["label"], e["target"]) for e in projection["edges"]
            if e["source"]=="control:100:test"} == {
                ("true","control:100:refuse"), ("false","control:100:exit")}


def test_request_root_detail_keeps_the_selected_request_instead_of_full_dispatcher():
    held = _with_flows(reads={'flow_requests': [
        {'application_name':'example', 'application_request_id':'100:run',
        'request_name':'run', 'code_symbol_id':100, 'node_key':'test'}]})
    held.focus(reading='flow', flow='example', request_id='100:run')
    held.double_click('control:100:test')
    projection = held.projection()
    assert projection['focus'] == {'flow':'example', 'request_id':'100:run', 'detail':True}
    assert {n['id'] for n in projection['nodes']} == {
        'control:100:test', 'control:100:call', 'control:100:exit'}
    assert not any(e['label'] == 'false' for e in projection['edges'])


def test_request_overview_keeps_activities_that_return_to_the_command_loop():
    held = _with_flows(reads={'flow_requests': [{'application_name':'example',
        'application_request_id':'100:execute', 'request_name':'execute',
        'code_symbol_id':100, 'node_key':'test'}]})
    base = _flow_rows()[0]
    _flow_reading(held).flow_steps = [
        {**base, 'node_key':'receive', 'kind':'loop', 'source_line':1, 'end_line':30,
         'to_key':'test', 'transition_kind':'body'},
        {**base, 'node_key':'test', 'kind':'condition', 'text':"name == 'execute'",
         'to_key':'execute', 'transition_kind':'true'},
        {**base, 'node_key':'test', 'kind':'condition', 'text':"name == 'execute'",
         'to_key':'other', 'transition_kind':'false'},
        {**base, 'node_key':'execute', 'kind':'call', 'text':'query.execute()',
         'source_line':11, 'end_line':11,
         'to_key':'receive', 'transition_kind':'next'},
        {**base, 'node_key':'other', 'kind':'call', 'text':'query.lint()',
         'source_line':12, 'end_line':12,
         'to_key':'receive', 'transition_kind':'next'},
    ]
    held.focus(reading='flow', application='example')
    held.double_click('request:100:execute')
    projection = held.projection()
    assert {n['id'] for n in projection['nodes']} == {'control:100:test', 'control:100:execute', 'request-return:100'}
    assert next(n for n in projection['nodes'] if n['id']=='request-return:100')['label'] == 'Await next request'
    assert len(projection['edges']) == 2
    held.double_click('control:100:test')
    assert held.projection()['focus']['detail'] is True
    assert {n['id'] for n in held.projection()['nodes']} == {'control:100:test', 'control:100:execute'}


def test_flow_right_click_opens_resolved_function_definition_in_its_own_file():
    held = _with_flows()
    _flow_reading(held).flow_steps = [
        {**row, **({'target_source_repository':'other', 'target_relative_path':'other/worker.py',
                   'target_start_line':72} if row['node_key']=='call' else {})}
        for row in _flow_rows()]
    held.focus(reading='flow', flow='example', detail=True)
    assert held.context_click('control:100:call') == {
        'identity': {'kind':'configured_file', 'root':'{apps}', 'relative_path':'other/other/worker.py'},
        'focus': {'line':72}}


def test_flow_input_right_click_opens_the_bound_handler_at_its_indexed_line():
    held = _with_flows(reads={'flow_commands': [
        {'application_name':'example', 'application_command_id':7,
        'command_name':'scan', 'code_symbol_id':100, 'node_key':'entry',
        'repository_key':'example', 'relative_path':'main.py', 'source_line':52}]})
    held.focus(reading='flow', application='example')
    assert held.context_click('command:7') == {
        'identity': {'kind':'configured_file', 'root':'{apps}', 'relative_path':'example/main.py'},
        'focus': {'line':52}}


def test_application_map_is_scoped_and_has_no_estate_navigation(monkeypatch):
    flows = _with_flows()._read['flows']
    class Control:  # the shared Control's governed flow reads (#1360)
        def object_map_flows(self): return flows
        def object_map_flow_commands(self): return []
        def object_map_flow_operations(self): return []
        def object_map_flow_requests(self): return []
        def map_layout(self, *_): return None  # its layout persistence (#1492): none saved
        # Its overview is the application's code structure (#1826): nothing indexed here.
        def object_map_structure_children(self, *_): return []
        def object_map_structure_links(self, *_): return []
        def object_map_structure_governance(self, *_): return []
        def object_map_application(self, *_): return []
    held = ObjectMap.for_application('example', Control())
    assert held.projection()['subject'] == {'kind':'application', 'application':'example'}
    # It opens on the application's own structure (#1826), with no estate navigation.
    assert held.projection()['projection'] == 'structure'
    assert [s['label'] for s in held.projection()['path']] == ['example']
    # Its Flow reading beside it stays the application's.
    held.focus(reading='flow')
    assert held.projection()['focus']['application'] == 'example'
    assert all(s['label'] != 'Applications' for s in held.projection()['path'])
    with pytest.raises(module.AppError, match='another application'):
        held.focus(application='missing')
    with pytest.raises(module.AppError, match='no flow'):
        held.focus(flow='missing')


def test_architecture_factory_holds_only_the_object_reading():
    reads = []
    class Control:
        def map_layout(self, *_): return None  # its layout persistence (#1492): none saved
        def __getattr__(self, name):
            if not name.startswith('object_map_'):
                raise AttributeError(name)
            return lambda *_: reads.append(name) or []
    held = ObjectMap.for_architecture('local', Control())
    # Its Data Flow reading (#1642) reads nothing at construction.
    assert len(reads) == 5
    # It opens on the code index's structure (#1773): one structure read draws it.
    assert held.projection()['readings'] == ['structure', 'data_flow']
    # With nothing selected, its details are the estate's governance deficiencies (#1773 Phase 5).
    assert reads[5:] == ['object_map_structure_children', 'object_map_structure_governance',
                         'object_map_application']
    assert not any(name.startswith('object_map_flow') for name in reads)


def test_process_backbone_keeps_alternatives_and_never_claims_run_frequencies():
    held = _with_flows()
    held.focus(reading='flow', flow='example')
    projection = held.projection()
    process = projection['process']
    assert process['basis'] == 'static'
    assert process['measurements'] is None
    assert process['nodes']['control:100:call'] == 'primary'
    assert process['alternative_count'] > 0
    assert set(process['edges']) == {e['id'] for e in projection['edges']}
    assert all(role in ('primary','alternative','failure') for role in process['edges'].values())


def test_each_flow_screen_states_its_notice() -> None:  # #1438
    held = _with_flows()
    held.focus(reading='flow', flow='example')
    # A process route: read from the code; the fixture's rows are partially covered.
    assert held.projection()['notice'] == (
        'Static process route · no recorded run selected'
        ' · Partial coverage: context-manager exit/suppression')
    # Nothing to draw: why, by what the screen is focused on.
    empty = {'nodes': [], 'edges': []}
    held._reading.screen = {'flow': 'example', 'request_id': 'execute'}
    assert held._reading.notice(empty) == 'No flow steps are available for this input.'
    held._reading.screen = {'flow': None, 'application': 'example'}
    assert held._reading.notice(empty) == 'No indexed inputs are available for this application.'
    # An estate with no entries is another map: its reads are its construction (#1482 D7).
    empty_estate = _with_flows(reads={'flows': []})
    empty_estate.focus(reading='flow', flow=None)
    assert empty_estate.projection()['nodes'] == []
    assert empty_estate.projection()['notice'] == 'No application entries are indexed.'


def test_an_empty_object_screen_says_nothing_is_published_and_a_drawn_one_nothing() -> None:  # #1438
    held = _with_flows()
    assert held.projection()['notice'] == ('' if held.projection()['nodes']
                                           else 'No inferred-architecture areas are published.')
    # The read is fixed when the map is opened (#1482 C3): a map of nothing read.
    held = ObjectMap(dict(held.subject), OBJECT_PROJECTION,
                     {key: [] if isinstance(value, list) else value
                      for key, value in held._read.items()})
    held.focus(level='estate')
    assert held.projection()['nodes'] == []
    assert held.projection()['notice'] == 'No inferred-architecture areas are published.'


def test_the_map_declares_what_each_of_its_readings_reads_as() -> None:  # #1438
    held = _with_flows()
    projection = held.projection()
    assert projection['readings'] == [OBJECT_PROJECTION, DATA_FLOW_PROJECTION, FLOW_PROJECTION]
    assert projection['reading_labels'] == {OBJECT_PROJECTION: 'Object Map',
                                            DATA_FLOW_PROJECTION: 'Data Flow',
                                            FLOW_PROJECTION: 'Flow Charts'}


def test_the_flow_chart_states_its_labels_callees_and_details(  # #1453
) -> None:
    held = _with_flows()
    held.focus(reading='flow', flow='example')
    nodes = {n['id']: n for n in held.projection()['nodes']}
    assert (nodes['control:100:entry']['label'], nodes['control:100:exit']['label']) == (
        'Start', 'Complete / return')
    # A resolved callee: the call has one; the entry never shows one, but opens its detail.
    assert [nodes[k]['has_callee'] for k in ('control:100:entry', 'control:100:call')] == [
        False, True]
    assert {k for k, n in nodes.items() if n['can_open_details']} == {
        'control:100:entry', 'control:100:call'}
    # Off the process route the steps keep their own labels; a callee is still stated.
    held.focus(reading='flow', flow='example', detail=True)
    nodes = {n['id']: n for n in held.projection()['nodes']}
    assert nodes['control:100:entry']['label'] == 'run'
    assert (nodes['control:100:call']['has_callee'], nodes['control:100:call']['can_open_details']) == (
        True, True)


def test_failure_paths_are_revealable_without_changing_the_successful_route():
    held = _with_flows()
    base = _flow_rows()[0]
    _flow_reading(held).flow_steps = _flow_rows() + [
        {**base, 'node_key':'call', 'kind':'call', 'text':'next_task(arg)',
         'to_key':'failed', 'transition_kind':'exception', 'target_code_symbol_id':200},
        {**base, 'node_key':'failed', 'kind':'exception_exit', 'to_key':None, 'transition_kind':None}]
    held.focus(reading='flow', flow='example')
    projection = held.projection()
    assert projection['process']['nodes']['control:100:failed'] == 'failure'
    assert projection['process']['nodes']['control:100:exit'] == 'primary'
    assert projection['process']['failure_count'] > 0
    for edge in projection['edges']:
        if edge['target'] == 'control:100:failed':
            assert projection['process']['edges'][edge['id']] == 'failure'


def test_function_detail_has_an_authoritative_path_back_to_its_parent():
    held = _with_flows()
    held.focus(reading='flow', flow='example')
    parent = held.projection()
    held.double_click('control:100:entry')
    child = held.projection()
    assert child['view']['key'] != parent['view']['key']
    assert parent['view']['key'] in [step['key'] for step in child['view']['ancestors']]
    assert child['path'][-1]['focus']['detail'] is True
    held.focus(**parent['focus'])
    assert held.projection()['view']['key'] == parent['view']['key']


def test_backbone_does_not_prefer_a_branch_for_repeated_accessors_on_the_same_owner():
    # All routes are source-witnessed. Repeated property reads must not make
    # a longer optional branch more prominent than the simpler successful one.
    elements = [({'id':key,'kind':kind, **({'receiver':'source'} if key in ('work','accessor') else {})}, {})
                for key,kind in [('start','activity_entry'),('work','activity'),('choice','condition'),
                                 ('accessor','activity'),('end','activity_exit')]]
    relations = [({'id':f'{a}-{b}','source':a,'target':b,'label':''}, {}) for a,b in
                 [('start','work'),('work','choice'),('choice','accessor'),('accessor','end'),('choice','end')]]
    process = FlowReading._process_reading(elements, relations)
    assert process['nodes']['work'] == 'primary'
    assert process['nodes']['accessor'] == 'alternative'
    assert process['edges']['choice-end'] == 'primary'


def test_negative_request_guard_follows_its_false_branch_and_preserves_request_context():
    held = _with_flows(reads={'flow_requests': [
        {'application_name':'example', 'application_request_id':'100:task',
        'request_name':'task', 'request_branch':'false', 'code_symbol_id':100,
        'node_key':'guard'}]})
    base = _flow_rows()[0]
    _flow_reading(held).flow_steps = [
        {**base, 'node_key':'guard', 'kind':'condition', 'text':"name != 'task'",
         'commands':['request-false:task'], 'to_key':'reject', 'transition_kind':'true'},
        {**base, 'node_key':'guard', 'kind':'condition', 'text':"name != 'task'",
         'commands':['request-false:task'], 'to_key':'create', 'transition_kind':'false'},
        {**base, 'node_key':'reject', 'kind':'raise', 'text':'Unknown request',
         'to_key':'error', 'transition_kind':'exception'},
        {**base, 'node_key':'create', 'kind':'call', 'text':'hydrate_task()',
         'to_key':'exit', 'transition_kind':'next'},
        {**base, 'node_key':'error', 'kind':'exception_exit', 'to_key':None, 'transition_kind':None},
        {**base, 'node_key':'exit', 'kind':'exit', 'to_key':None, 'transition_kind':None},
    ]
    held.focus(reading='flow', flow='example', request_id='100:task', detail=True)
    projection = held.projection()
    assert {n['id'] for n in projection['nodes']} == {'control:100:guard','control:100:create','control:100:exit'}
    assert next(e for e in projection['edges'] if e['source']=='control:100:guard')['label'] == 'false'
    assert projection['path'][-1]['focus']['request_id'] == '100:task'


# -- the estate's panels and navigation (#1633) -------------------------------------

def test_every_area_is_a_panel_with_its_label_and_its_statement_as_rollover() -> None:
    nodes = _architecture().projection()["nodes"]

    # Each area is one box stating its title; the Console map box draws it (#1646).
    boxes = {n["id"]: n for n in nodes if "title" in n}
    assert set(boxes) == {"area:10", "area:20", "area:30"}
    assert boxes["area:10"]["title"] == "Core"
    # The purpose statement is the header's rollover, never drawn text.
    assert boxes["area:10"]["hint"] == "The core objects."
    # An area holding objects also opens in place through the +/- (#1654); an empty one
    # supports only its relationship action.
    assert {box: [a["kind"] for a in one["actions"]] for box, one in boxes.items()} == {
        "area:10": ["toggle", "relations"], "area:20": ["toggle", "relations"],
        "area:30": ["relations"]}
    # No part of a box is projected: its header and controls are the Console's.
    assert not [n for n in nodes if n["kind"] in ("header", "relations", "controls")]


def test_an_estate_area_opens_in_place_through_its_toggle_and_closes_again() -> None:
    """#1654: the +/- on an area opens it where it is -- its objects its rows, each a press
    on its object -- and closes it; nothing else on the estate changes."""
    object_map = _architecture()
    before = object_map.projection()
    toggle = next(a for n in before["nodes"] if n["id"] == "area:10" for a in n["actions"]
                  if a["kind"] == "toggle")
    assert toggle["expanded"] is False

    object_map.click(toggle["id"])
    opened = object_map.projection()
    area = next(n for n in opened["nodes"] if n["id"] == "area:10")
    assert area["expanded"] is True
    rows = [n for n in opened["nodes"] if n.get("parent") == "area:10"]
    assert rows and all(n["kind"] == "column" for n in rows)
    # The screen stays the estate.
    assert opened["path"] == before["path"]

    object_map.click(toggle["id"])
    closed = object_map.projection()
    assert next(n for n in closed["nodes"] if n["id"] == "area:10")["expanded"] is False
    assert not [n for n in closed["nodes"] if n.get("parent") == "area:10"]


def test_an_estate_area_toggle_is_expand_collapse_and_several_stay_open() -> None:
    """#1636 (user ruling 2026-11-29): an Estate area's +/- is its own registered action,
    Expand/Collapse -- the same toggle and opened state -- and several areas stay open at
    once."""
    object_map = _architecture()
    toggles = {n["id"]: a for n in object_map.projection()["nodes"] for a in n.get("actions") or []
               if a["kind"] == "toggle"}
    assert {area: one["action_id"] for area, one in toggles.items()} == {
        "area:10": "toggle_area_objects", "area:20": "toggle_area_objects"}
    for one in toggles.values():
        object_map.click(one["id"])
    opened = object_map.projection()
    for area in toggles:
        assert next(n for n in opened["nodes"] if n["id"] == area)["expanded"] is True
        assert [n for n in opened["nodes"] if n.get("parent") == area]


def test_an_opened_area_row_is_its_object() -> None:
    """#1654: a double-click on an opened area's row is a double-click on the object it is."""
    by_row, by_object = _architecture(), _architecture()
    for one in (by_row, by_object):
        one.click(next(a["id"] for n in one.projection()["nodes"] if n["id"] == "area:10"
                       for a in n["actions"] if a["kind"] == "toggle"))
    row = next(n for n in by_row.projection()["nodes"] if n.get("parent") == "area:10"
               and n["kind"] == "column")
    logical = row["id"][len("row:"):].split("@")[0]
    by_object.projection()
    assert by_row.double_click(row["id"]) == by_object.double_click(logical)
    assert by_row.projection()["path"] == by_object.projection()["path"]


def test_the_estate_states_no_tiers_its_dependencies_are_its_lines() -> None:
    """#1656 (#1633 amended): dependency tiers are no presentation requirement -- the
    estate states no tier labels and no layer for the layout to keep; Core's published
    reliance on Edge is its line."""
    projected = _architecture().projection()
    assert not [n for n in projected["nodes"] if n["kind"] == "tier" or "layer" in n]
    assert ("area:10", "area:20") in {(e["source"], e["target"]) for e in projected["edges"]}


def test_each_area_panel_states_its_objects_and_their_evaluations() -> None:
    nodes = {n["id"]: n for n in _architecture().projection()["nodes"]}

    # Each box states what it holds and its objects' evaluations (#1646).
    assert nodes["area:10"]["summary"] == "2 objects"
    assert nodes["area:20"]["summary"] == "1 object"
    assert nodes["area:30"]["summary"] == "No mapped objects"
    assert nodes["area:10"]["evaluation"] == {"supported": 2}
    assert nodes["area:20"]["evaluation"] == {"unevaluated": 1}
    assert "evaluation" not in nodes["area:30"]


def test_an_objects_responsibility_is_its_header_rollover() -> None:
    held = _architecture()
    held.focus(level="area", area_id=10)
    boxes = {n["id"]: n for n in held.projection()["nodes"] if "title" in n}

    assert boxes["claim:1"]["hint"] == "Alpha things"
    assert boxes["area:20"]["hint"] == "The edge objects."
    # A logical object's box states its governed kind, never a physical one (#1650).
    assert boxes["claim:1"]["object_type"] == "canonical_object"
    # A logical object's controls are the view's pill's: it supports none of its own.
    assert boxes["claim:1"]["actions"] == []


def test_a_double_click_on_an_area_drills_to_its_screen_and_never_rearranges_the_estate() -> None:
    held = _architecture()
    estate = _ids(_objects(held.projection()["nodes"]))

    assert held.double_click("area:10") is None
    assert held.projection()["focus"] == {"level": "area", "area_id": 10, "hidden_relationships": ["area:20", "claim:4"]}
    held.focus(level="estate")
    assert _ids(_objects(held.projection()["nodes"])) == estate


def test_relationship_lines_turn_off_and_on_for_the_whole_view_and_for_one_panel() -> None:
    held = _architecture()
    hide = next(a for a in held.projection()["actions"]
                if a["role"] == {"act": "hide", "on": "hidden_relationships"})
    held.focus(**hide["command"]["focus"])
    projected = held.projection()
    assert projected["edges"] == []
    show = next(a for a in projected["actions"]
                if a["role"] == {"act": "show", "on": "hidden_relationships"})
    held.focus(**show["command"]["focus"])
    assert _ids(held.projection()["edges"]) == ["link:10:20"]

    # One panel's control: its lines alone.
    held.click("relations:area:10")
    assert held.projection()["edges"] == []
    held.click("relations:area:10")
    assert _ids(held.projection()["edges"]) == ["link:10:20"]


def test_a_logical_object_drills_into_its_physical_map_by_its_published_identity() -> None:
    held = ObjectMap({"kind": "inferred_architecture", "installation": "admin"}, OBJECT_PROJECTION, {
        **{name: [dict(r) for r in rows] for name, rows in READ.items()},
        "claims": [{**_claim(1, "Alpha"), "owner_code_symbol_id": 77}, _claim(2, "Beta"),
                   _claim(3, "Gamma", None), _claim(4, "Delta")]})
    held.focus(level="area", area_id=10)

    assert held.double_click("claim:1") == {
        "identity": {"kind": "database_schema", "code_symbol_id": 77}}
    # An object with no published owner drills to its object screen, as before.
    assert held.double_click("claim:2") is None
    assert held.projection()["focus"]["level"] == "object"


def test_a_code_objects_physical_map_opens_by_its_symbol_with_no_database_scope(
        monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[Any, ...]] = []
    held_nodes: list[str] = []

    class _Control:
        def object_map_table_context(self, *args: Any) -> list[dict[str, Any]]:
            asked.append(args)
            return [{"root_count": 1, "root_id": "symbol:77", "nodes": [
                {"id": "symbol:77", "kind": "code", "label": "rey_lib.load.Source",
                 "identity": {"code_symbol_id": 77, "dotted_identity": "rey_lib.load.Source",
                              "object_type": "class"}},
                {"id": "db:5", "kind": "table", "label": None,
                 "identity": {"schema": "control", "name": "run", "object_type": "table",
                              "signature": ""}}],
                "edges": [{"id": "reference:9", "source": "symbol:77", "target": "db:5",
                           "kind": "reads", "from_member": None, "to_member": None}]}]

    from rey_lib.repository_map.index_object import IndexClass
    from tests.test_map_objects import _index

    # The symbol is read as the index publishes it; the database object it reaches is
    # held as the index's reference -- there is no live database to list.
    monkeypatch.setattr("rey_lib.inferred_architecture.object_map.IndexObject.read",
                        lambda control, symbol: _index(IndexClass, symbol, "class"))
    real_hold = ObjectMap.hold_node

    def hold(self: ObjectMap, node: dict[str, Any], *also: str) -> None:
        held_nodes.append(node["id"])
        real_hold(self, node, *also)

    monkeypatch.setattr(ObjectMap, "hold_node", hold)
    held = ObjectMap.for_code_object(77, installation="admin", control=_Control())

    # No catalog and no schema: the read names the symbol alone.
    assert asked[0][0] is None and asked[0][2] is None and asked[0][4] == "symbol:77"
    assert held_nodes == ["symbol:77", "db:5"]
    assert type(held.object_named("db:5")).__name__ == "MapIndexedDatabaseObject"
    inspected = held.inspect()
    assert inspected["subject"] == {"kind": "database_schema", "code_symbol_id": 77}
    assert [step["value"] for step in inspected["path"]] == ["symbol:77"]
    assert {element["id"] for element in inspected["elements"]} == {"symbol:77", "db:5"}


def test_a_code_objects_map_holds_its_objects_from_the_context_read_alone() -> None:
    """#1840: each code object the context read draws carries its published symbol as
    code.f_index_object states it, as each member does (#1561): the map is built from that
    one read, never reading the objects one at a time -- and draws exactly what it drew
    when it read them one at a time."""
    published = {
        77: {"code_symbol_id": 77, "symbol_kind": "class", "name": "Source",
             "qualified_name": "Source", "dotted_identity": "rey_lib.load.Source",
             "is_public": True, "owner_code_symbol_id": None},
        78: {"code_symbol_id": 78, "symbol_kind": "function", "name": "load",
             "qualified_name": "load", "dotted_identity": "rey_lib.load.load",
             "is_public": True, "owner_code_symbol_id": None},
    }

    class _Control:
        def __init__(self, stated: bool) -> None:
            self.stated = stated
            self.single_reads: list[int] = []

        def object_map_table_context(self, *args: Any) -> list[dict[str, Any]]:
            def node(symbol: int, dotted: str, kind: str) -> dict[str, Any]:
                row = {"id": f"symbol:{symbol}", "kind": "code", "label": dotted,
                       "identity": {"code_symbol_id": symbol, "dotted_identity": dotted,
                                    "object_type": kind}}
                return {**row, "index_object": dict(published[symbol])} if self.stated else row
            return [{"root_count": 1, "root_id": "symbol:77", "nodes": [
                node(77, "rey_lib.load.Source", "class"), node(78, "rey_lib.load.load", "function")],
                "edges": [{"id": "call:1", "source": "symbol:77", "target": "symbol:78",
                           "kind": "calls", "from_member": None, "to_member": None}]}]

        def index_object(self, code_symbol_id: int) -> dict[str, Any] | None:
            self.single_reads.append(code_symbol_id)
            return dict(published[code_symbol_id])

        def map_layout(self, *_: Any) -> None:
            return None

    stated, read_singly = _Control(stated=True), _Control(stated=False)
    from_set = ObjectMap.for_code_object(77, installation="admin", control=stated)
    one_by_one = ObjectMap.for_code_object(77, installation="admin", control=read_singly)
    # Built from the one read: no object read on its own.
    assert stated.single_reads == []
    assert sorted(read_singly.single_reads) == [77, 78]
    # The same objects, and the same map drawn.
    assert from_set.object_named("symbol:78") == one_by_one.object_named("symbol:78")
    assert from_set.projection() == one_by_one.projection()


def _method(member_id: str, symbol: int, owner: int, name: str) -> dict[str, Any]:
    """A class's member row as the context read lists it, its published symbol's facts."""
    return {"id": member_id, "name": name, "member_kind": "method", "is_public": True,
            "code_symbol_id": symbol, "symbol_kind": "method", "qualified_name": name,
            "dotted_identity": f"pkg.{name}", "owner_code_symbol_id": owner,
            "owner_symbol_kind": "class"}


def test_an_areas_objects_are_their_classes_panels_from_one_set_read(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """#1633 option 2: an area's logical objects with published owners are drawn as the
    database Object Map draws a Python class -- members, +/-, member-line, relationship
    and neighbour controls -- from one context read of the owners as a set of roots."""
    asked: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _Control:
        def object_map_table_context(self, *args: Any, **named: Any) -> list[dict[str, Any]]:
            asked.append((args, named))
            return [{"root_count": 2, "nodes": [
                {"id": "symbol:77", "kind": "code", "label": "pkg.Alpha",
                 "identity": {"code_symbol_id": 77, "dotted_identity": "pkg.Alpha",
                              "object_type": "class"},
                 "members": [_method("member:771", 771, 77, "load")]},
                {"id": "symbol:88", "kind": "code", "label": "pkg.Beta",
                 "identity": {"code_symbol_id": 88, "dotted_identity": "pkg.Beta",
                              "object_type": "class"},
                 "members": [_method("member:881", 881, 88, "save")]}],
                "edges": [{"id": "call:1", "source": "symbol:77", "target": "symbol:88",
                           "kind": "calls", "from_member": "member:771",
                           "to_member": "member:881"}]}]

    from rey_lib.repository_map.index_object import IndexClass
    from tests.test_map_objects import _index

    monkeypatch.setattr("rey_lib.inferred_architecture.object_map.IndexObject.read",
                        lambda control, symbol: _index(IndexClass, symbol, "class"))
    held = ObjectMap({"kind": "inferred_architecture", "installation": "admin"},
                     OBJECT_PROJECTION, {
                         **{name: [dict(r) for r in rows] for name, rows in READ.items()},
                         "claims": [{**_claim(1, "Alpha"), "owner_code_symbol_id": 77},
                                    {**_claim(2, "Beta"), "owner_code_symbol_id": 88},
                                    _claim(3, "Gamma", None), _claim(4, "Delta")]},
                     control=_Control())
    held.focus(level="area", area_id=10)
    projected = held.projection()
    held.projection()

    # One read, for the area's owners as a set, however often the screen is drawn.
    assert len(asked) == 1 and asked[0][1] == {"nodes": ["symbol:77", "symbol:88"]}
    parts = {node["id"]: node for node in projected["nodes"]}
    # Each object one class box: its title, its member rows, its hint -- and no actions
    # of its own: the view's pill holds them (the user, 2026-11-24; #1646).
    assert parts["claim:1"]["title"] == "Alpha"
    assert parts["claim:1"]["actions"] == []
    # Drawn as its class's box, it is still a logical object.
    assert parts["claim:1"]["object_type"] == "canonical_object"
    # Collapsed, the two lines from Alpha to Beta are one line through a pill stating its
    # two connections (#1719); no row is drawn for a line it took.
    count = parts["pill:lines:claim:1>claim:2"]
    assert (count["kind"], count["label"]) == ("transform", "2")
    assert "member:771" not in parts
    # Expanded, each line is drawn; its rows are methods (#1650).
    opened = next(action for action in projected["actions"]
                  if action["role"]["on"] == "opened")
    held.focus(**opened["command"]["focus"])
    projected = held.projection()
    parts = {node["id"]: node for node in projected["nodes"]}
    assert not [one for one in parts if one.startswith("pill:lines:")]
    assert parts["member:771"]["member_kind"] == "method"
    assert {one["kind"] for one in projected["nodes"] if one.get("parent") == "claim:1"} == {
        "column"}
    assert not [one for one in projected["nodes"]
                if one.get("parent") == "claim:1" and one.get("actions")]
    assert parts["claim:1"]["hint"] == "Alpha things"
    assert {action["role"]["on"] for action in projected["actions"]} == {
        "opened", "hidden_connections", "hidden_relationships"}
    # The member line, solid, from the member it leaves to the member it reaches.
    member_lines = [edge for edge in projected["edges"] if edge.get("from_member")]
    assert [(edge["source"], edge["target"]) for edge in member_lines] == [
        ("member:771", "member:881")]

    # The pill's member-line control hides them alone; the header line stays.
    hide = next(action for action in projected["actions"]
                if action["role"] == {"act": "hide", "on": "hidden_connections"})
    held.focus(**hide["command"]["focus"])
    assert not [edge for edge in held.projection()["edges"] if edge.get("from_member")]
    assert [edge for edge in held.projection()["edges"] if not edge.get("from_member")]

    # A member row drills into its class's physical Object Map.
    assert held.double_click("member:881") == {
        "identity": {"kind": "database_schema", "code_symbol_id": 88}}


def test_a_schema_map_still_requires_its_database_schema() -> None:
    with pytest.raises(ConfigError, match="DatabaseSchema"):
        ObjectMap({"kind": "database_schema", "connection": "c", "catalog": "k", "schema": "s"},
                  SCHEMA_PROJECTION, {})


# -- the Data Flow reading (#1642) ---------------------------------------------------

def _operation_row(member_id: str, symbol: int, owner: int, name: str,
                   **facts: Any) -> dict[str, Any]:
    """A member row as the context read lists it once code.f_index_object states its Python
    facts (#1642): its declared parameters, returns, assignments and call arguments."""
    return {**_method(member_id, symbol, owner, name), "outgoing": [], "incoming": [],
            "members": [], "parameters": [], "return_sites": [], "assignments": [], **facts}


def _parameter(name: str, ordinal: int, annotation: str | None = None) -> dict[str, Any]:
    return {"name": name, "ordinal": ordinal, "parameter_kind": "positional",
            "has_default": False, "is_optional": False, "annotation": annotation}


def _argument(ordinal: int, expression: str, keyword: str | None = None,
              kind: str = "expression") -> dict[str, Any]:
    return {"ordinal": ordinal, "keyword": keyword, "argument_form": "keyword" if keyword
            else "positional", "argument_kind": kind, "expression": expression}


def _call(relationship: int, target: int | None, identity: str, *arguments: dict[str, Any],
          target_parameters: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    return {"code_relationship_id": relationship, "edge_kind": "call",
            "source_code_symbol_id": 771, "target_code_symbol_id": target,
            "target_code_file_id": None, "source_identity": "pkg.load",
            "target_identity": identity, "to_reference": identity, "target_kind": "method",
            "resolution": "semantic_binding", "is_resolved": target is not None,
            "is_test": False, "source_line": 10, "source_column": 4,
            "code_edge_id": relationship, "arguments": list(arguments),
            "target_parameters": list(target_parameters)}


_SAVE_PARAMETERS = (_parameter("self", 0), _parameter("rows", 1, "list"),
                    _parameter("mode", 2, "str"))
_LOAD = _operation_row(
    "symbol:771", 771, 77, "load",
    parameters=[_parameter("self", 0), _parameter("path", 1, "str"), _parameter("mode", 2, "str"),
                _parameter("limit", 3, "int")],
    assignments=[{"source_line": 5, "source_column": 8, "target_kind": "name",
                  "target_chain": "rows", "attribute_name": None, "is_augmented": False},
                 # An input the operation reassigns: which value is passed is not published.
                 {"source_line": 6, "source_column": 8, "target_kind": "name",
                  "target_chain": "limit", "attribute_name": None, "is_augmented": False}],
    return_sites=[{"ordinal": 0, "source_line": 12, "has_value": True,
                   "value_kind": "name_chain", "value_chain": "rows"}],
    outgoing=[
        # rows positionally, mode by keyword, a literal: two established movements.
        _call(1, 881, "pkg.save", _argument(0, "rows"), _argument(1, "mode", "mode"),
              _argument(2, "'w'", kind="string_literal"), _argument(3, "limit"),
              target_parameters=_SAVE_PARAMETERS),
        # Unresolved: nothing reaches a known operation.
        _call(2, None, "open", _argument(0, "path")),
        # A composed expression is not the input itself.
        _call(3, 991, "pkg.log", _argument(0, "path.upper()")),
    ])
_SAVE = _operation_row("symbol:881", 881, 88, "save", parameters=list(_SAVE_PARAMETERS))


def _data_flow_map(monkeypatch: pytest.MonkeyPatch,
                   load: dict[str, Any] | None = None) -> ObjectMap:
    """The architecture map with area 10's classes Alpha (load) and Beta (save) read."""
    loaded = dict(_LOAD if load is None else load)

    class _Control:
        def object_map_table_context(self, *args: Any, **named: Any) -> list[dict[str, Any]]:
            return [{"root_count": 2, "nodes": [
                {"id": "symbol:77", "kind": "code", "label": "pkg.Alpha",
                 "identity": {"code_symbol_id": 77, "dotted_identity": "pkg.Alpha",
                              "object_type": "class"}, "members": [dict(loaded)]},
                {"id": "symbol:88", "kind": "code", "label": "pkg.Beta",
                 "identity": {"code_symbol_id": 88, "dotted_identity": "pkg.Beta",
                              "object_type": "class"}, "members": [dict(_SAVE)]}],
                "edges": []}]

    from rey_lib.repository_map.index_object import IndexClass, IndexObject
    from tests.test_map_objects import _index

    def read(_control: Any, symbol: int) -> Any:
        return (IndexObject.from_row(_SAVE) if symbol == 881
                else _index(IndexClass, symbol, "class"))

    monkeypatch.setattr("rey_lib.inferred_architecture.object_map.IndexObject.read", read)
    return ObjectMap({"kind": "inferred_architecture", "installation": "admin"},
                     OBJECT_PROJECTION, {
                         **{name: [dict(r) for r in rows] for name, rows in READ.items()},
                         "claims": [{**_claim(1, "Alpha"), "owner_code_symbol_id": 77},
                                    {**_claim(2, "Beta"), "owner_code_symbol_id": 88},
                                    _claim(3, "Gamma", None), _claim(4, "Delta")]},
                     control=_Control())


def _operation_screen(held: ObjectMap) -> dict[str, Any]:
    """Data Flow tab, area 10, then a double-click on load's member row."""
    held.focus(reading=DATA_FLOW_PROJECTION, level="area", area_id=10)
    held.projection()
    assert held.double_click("symbol:771") is None
    return held.projection()


def test_the_data_flow_tab_draws_only_the_movement_the_index_establishes(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """#1642: an operation's Data Flow -- its inputs, assigned locals and returns as rows,
    each input or local passed exactly as written into a resolved call as a line: to the
    parameter a keyword names, else to the callee's panel. Nothing else is drawn."""
    projected = _operation_screen(_data_flow_map(monkeypatch))

    assert projected["projection"] == DATA_FLOW_PROJECTION
    assert projected["focus"]["level"] == "operation"
    assert [node["id"] for node in projected["nodes"] if node.get("expandable")] == [
        "symbol:771", "symbol:881"]
    rows = [node["label"] for node in projected["nodes"]
            if node["kind"] == "column" and node["parent"] == "symbol:771"]
    assert rows == ["self", "path: str", "mode: str", "limit: int", "rows =", "limit =",
                    "return rows"]
    # An input row is a parameter; an assigned local and a return state no kind (#1650).
    kinds = {node["label"]: node.get("member_kind") for node in projected["nodes"]
             if node["kind"] == "column" and node["parent"] == "symbol:771"}
    assert kinds["path: str"] == "parameter" and kinds["rows ="] is None
    assert projected["nodes"][0]["object_type"] == "method"
    # limit is an input and reassigned: both rows, and no line from either.
    # A positional line reaches the callee's box; the Console attaches it (#1646).
    assert {(edge["source"], edge["target"]) for edge in projected["edges"]} == {
        ("assigned:771:rows", "symbol:881"),
        ("input:771:mode", "input:881:mode")}
    assert projected["nodes"][0]["title"] == "pkg.load"
    assert projected["nodes"][0]["actions"] == []
    assert [step["label"] for step in projected["path"]] == ["Estate", "Core", "load"]
    assert projected["notice"] == ""


def test_every_data_flow_row_and_passing_is_its_held_object(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """#1700: each Data Flow row is its one held map object -- a declared input its
    MapCodeParameter, an assigned local its MapLocalVariable holding every published
    assignment site of it, a return its MapReturnSite -- owned by its operation; each
    established passing is its held ArgumentPass, its ends the held source and the
    parameter (or callee) it lands on. A local assigned twice is one object, one row."""
    from rey_lib.inferred_architecture.map_objects import (
        MapCodeParameter, MapLocalVariable, MapReturnSite,
    )
    from rey_lib.inferred_architecture.map_relationship import ArgumentPass
    from rey_lib.repository_map.index_object import CODE_SYMBOL, IndexIdentity

    twice = {"source_line": 9, "source_column": 8, "target_kind": "name",
             "target_chain": "rows", "attribute_name": None, "is_augmented": True}
    held = _data_flow_map(monkeypatch, {**_LOAD, "assignments": [*_LOAD["assignments"], twice]})
    projected = _operation_screen(held)
    load, save = IndexIdentity(CODE_SYMBOL, 771), IndexIdentity(CODE_SYMBOL, 881)

    rows = held.object_named("assigned:771:rows")
    assert type(rows) is MapLocalVariable and rows.map_identity == (load, "local_variable", "rows")
    assert [site.source_line for site in rows.assignments] == [5, 9]
    assert [node["label"] for node in projected["nodes"]
            if node.get("parent") == "symbol:771"].count("rows =") == 1
    mode = held.object_named("input:771:mode")
    assert type(mode) is MapCodeParameter and mode.owner == load and mode.annotation == "str"
    assert held.object_named("input:881:mode").owner == save
    assert type(held.object_named("returned:771:0")) is MapReturnSite
    # The lines are unchanged; each passing is its held relationship.
    assert {(edge["source"], edge["target"]) for edge in projected["edges"]} == {
        ("assigned:771:rows", "symbol:881"), ("input:771:mode", "input:881:mode")}
    positional = held.relationship(("argument_pass", 1, 0))
    keyword = held.relationship(("argument_pass", 1, 1))
    assert isinstance(positional, ArgumentPass) and positional.argument.expression == "rows"
    assert held.ends(positional) == (rows, held.object_named("symbol:881"))
    assert held.ends(keyword) == (mode, held.object_named("input:881:mode"))
    # A reassigned input and a literal pass nothing established: no relationship.
    assert held.relationship(("argument_pass", 1, 3)) is None
    assert held.relationship(("argument_pass", 1, 2)) is None


def test_a_callee_opens_its_own_data_flow_and_the_operation_its_physical_map(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """#1642: a callee's panel opens that operation's Data Flow, the path keeps the way
    back, and the operation's own panel drills into its class's physical Object Map."""
    held = _data_flow_map(monkeypatch)
    _operation_screen(held)
    # A press on a box's header is its box's (#1646: the Console map box sends it).
    assert held.double_click("symbol:881") is None
    projected = held.projection()
    assert [step["label"] for step in projected["path"]] == ["Estate", "Core", "load", "save"]
    assert [node["id"] for node in projected["nodes"] if node.get("expandable")] == ["symbol:881"]
    assert held.double_click("symbol:881") == {
        "identity": {"kind": "database_schema", "code_symbol_id": 88}}
    held.focus(**projected["path"][2]["focus"])
    assert held.projection()["focus"]["code_symbol_id"] == 771


def test_the_selection_does_not_travel_to_the_data_flow_tab(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """#1490 preserved: the Object Map's selection is its screen's, never Data Flow's."""
    held = _data_flow_map(monkeypatch)
    held.focus(level="area", area_id=10)
    held.projection()
    held.click("claim:1")
    assert held.projection()["selected"] == "claim:1"
    held.focus(reading=DATA_FLOW_PROJECTION)
    assert held.projection()["selected"] is None


def test_an_operation_whose_facts_are_unpublished_says_so(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """#1642: a read that does not state the Python facts leaves them unknown -- the
    screen says so and draws no movement, never an empty flow as if there were none."""
    load = {key: value for key, value in _LOAD.items()
            if key not in ("parameters", "return_sites", "assignments")}
    load["outgoing"] = []
    projected = _operation_screen(_data_flow_map(monkeypatch, load))
    assert projected["edges"] == []
    assert projected["notice"].startswith("The index does not publish")


def test_repeated_lines_are_one_line_through_a_count_pill_while_either_box_is_collapsed() -> None:
    """#1719: the lines from one box to another -- their ends a box or its rows -- are one
    line through a pill stating their count while either box is collapsed; each is drawn
    once both are expanded; a single line is drawn as it is."""
    from rey_lib.inferred_architecture.map_presentation import MapPresentation

    def drawn(expanded: set[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        nodes = [{"id": box, "kind": "code", "expandable": True} for box in ("a", "b", "c")]
        nodes += [{"id": "a.1", "kind": "column", "parent": "a"},
                  {"id": "a.2", "kind": "column", "parent": "a"}]
        edges = [{"id": "e1", "kind": "calls", "source": "a.1", "target": "b"},
                 {"id": "e2", "kind": "calls", "source": "a.2", "target": "b"},
                 {"id": "e3", "kind": "reads", "source": "a", "target": "b"},
                 {"id": "e4", "kind": "calls", "source": "a", "target": "c"}]
        MapPresentation(SimpleNamespace(), {}).consolidate_lines(nodes, edges, expanded)
        return nodes, edges

    for expanded in (set(), {"a"}, {"b"}):
        nodes, edges = drawn(expanded)
        pill = next(node for node in nodes if node["id"] == "pill:lines:a>b")
        assert (pill["kind"], pill["label"]) == ("transform", "3")
        assert sorted((edge["source"], edge["target"]) for edge in edges) == [
            ("a", "c"), ("a", "pill:lines:a>b"), ("pill:lines:a>b", "b")]
    nodes, edges = drawn({"a", "b", "c"})
    assert sorted(edge["id"] for edge in edges) == ["e1", "e2", "e3", "e4"]
    assert not [node for node in nodes if node["id"].startswith("pill:")]

    # A relationship drawn through its own pill (#1477) is one line: folded, its pill goes.
    from rey_lib.inferred_architecture.map_presentation import RelationshipPill

    presentation = MapPresentation(SimpleNamespace(), {})
    nodes = [{"id": box, "kind": "code", "expandable": True} for box in ("a", "b")]
    call = RelationshipPill({"id": "r1", "kind": "calls", "source": "a", "target": "b"},
                            ("ref", "r1"), "CALL", changes_data=False)
    presentation.pills[call.id] = call
    nodes.append(call.node())
    edges = [*call.halves(), {"id": "e5", "kind": "reads", "source": "a", "target": "b"}]
    presentation.consolidate_lines(nodes, edges, set())
    assert [node["label"] for node in nodes if node.get("kind") == "transform"] == ["2"]
    assert call.id not in presentation.pills
    assert sorted(edge["id"] for edge in edges) == [
        "lines:a>b:from-pill", "lines:a>b:to-pill"]
