"""A table context changes the same live map; no selection opens another panel."""
from copy import deepcopy
from dataclasses import replace

import pytest

from rey_lib.db.database_objects import (
    DatabaseFunction,
    DatabaseObjectIdentity,
    DatabaseProcedure,
    DatabaseRoutineIdentity,
    DatabaseSchema,
    DatabaseView,
)
from rey_lib.errors.error_utils import AppError, ConfigError
from rey_lib.inferred_architecture import object_map as module
from rey_lib.inferred_architecture.map_objects import MapMethod
from rey_lib.repository_map.index_object import CODE_SYMBOL, IndexIdentity
from tests.test_object_map import _schema


def projected_focus(held):
    """The map's focus as its projection states it."""
    return held.projection()["focus"]


def _holding(schema, kind, signatures, name="named_object"):
    """The schema, also holding a view, or a routine in each of ``signatures`` (#1441)."""
    def identity(signature):
        parts = {"connection": schema.connection, "catalog": schema.catalog,
                 "schema": schema.schema, "name": name}
        return (DatabaseObjectIdentity(**parts) if kind == "view"
                else DatabaseRoutineIdentity(**parts, signature=signature))
    made = {"view": DatabaseView, "function": DatabaseFunction, "procedure": DatabaseProcedure}[kind]
    return replace(schema, **{kind + "s": tuple(made(identity=identity(one)) for one in signatures)})


def _published(node):
    """A drawn Python node's published symbol, as code.f_index_object answers it (#1488)."""
    identity = node["identity"]
    return {"code_symbol_id": identity["code_symbol_id"],
            "symbol_kind": identity["object_type"], "name": identity["name"].rsplit(".", 1)[-1],
            "qualified_name": identity["name"], "dotted_identity": identity["dotted_identity"],
            "is_public": True, "repository_key": identity.get("repository_key", ""),
            "relative_path": identity.get("relative_path", ""), "language": "python",
            "revision": "r1", "working_tree_status": "clean",
            "start_line": identity.get("start_line", 1), "start_column": 0, "end_line": 1,
            "end_column": 0, "name_line": 1, "name_column": 0, "returns_annotation": None,
            "is_generator": False, "code_file_id": 1, "repository_id": 1,
            "owner_code_symbol_id": None, "owner_symbol_kind": None,
            # Its owned members (#1489): every member the drawing lists is one of them.
            "members": [{"code_symbol_id": one["code_symbol_id"],
                         "symbol_kind": one["member_kind"], "name": one["name"],
                         "qualified_name": one["qualified_name"], "start_line": one["ordinal"]}
                        for one in node.get("members") or []],
            "outgoing": [], "incoming": [], "class_attributes": []}


def _published_member(node, member):
    """A drawn class's member row's published symbol (#1561): its own symbol, owned by
    the class, of the kind the read states it as."""
    return {**_published({"identity": {
                **node["identity"], "code_symbol_id": member["code_symbol_id"],
                "object_type": member["member_kind"], "name": member["qualified_name"],
                "dotted_identity": member["dotted_identity"], "start_line": member["ordinal"]}}),
            "is_public": member["is_public"],
            "owner_code_symbol_id": node["identity"]["code_symbol_id"],
            "owner_symbol_kind": node["identity"]["object_type"]}


def _published_symbols(rows):
    """Every published symbol a context read's rows draw (#1561): each Python node's, and
    each of its member rows'."""
    nodes = [node for row in rows for node in row.get("nodes") or []
             if (node.get("identity") or {}).get("dotted_identity")]
    return {**{node["identity"]["code_symbol_id"]: _published(node) for node in nodes},
            **{member["code_symbol_id"]: _published_member(node, member)
               for node in nodes for member in node.get("members") or []}}


def _index(monkeypatch, rows):
    """The shared Control's governed table-context read (#1360): its calls recorded.

    Every other schema the rows draw from is listed live as holding none of their
    objects -- each is held as its indexed reference (#1488 C) -- and each Python
    node is a published symbol the Control's index_object read answers.
    """
    calls = []
    nodes = [node for row in rows for node in row.get("nodes") or []]

    class Control:
        def object_map_table_context(self, catalog, provider, schema, table, node, installation,
                                     object_type="table", signature=""):
            calls.append(("object_map_table_context", {
                "catalog": catalog, "provider": provider, "schema": schema, "table": table,
                "node": node, "installation": installation,
                "object_type": object_type, "signature": signature}))
            return rows

        #: Every symbol the map asked the index for, one read each (#1561).
        symbols_read: list[int] = []

        def index_object(self, code_symbol_id):
            # The published symbol of a Python node or member the context read currently
            # returns.
            self.symbols_read.append(code_symbol_id)
            return _published_symbols(rows).get(code_symbol_id)

    held = _schema(control=Control(), index_installation="admin", database_provider="postgres")
    own = held._database
    for schema in sorted({str(node["identity"]["schema"]) for node in nodes
                          if (node.get("identity") or {}).get("schema")} - {own.schema}):
        held._hold_schema(DatabaseSchema(connection=own.connection, catalog=own.catalog,
                                         schema=schema))
    return held, calls


def test_context_projects_the_index_graph_and_returns_to_the_same_schema(monkeypatch):
    held, calls = _index(monkeypatch, [{
        "root_count": 1, "root_id": "db:1",
        "nodes": [
            {"id": "db:1", "kind": "table", "label": "control.run", "depth": 0, "identity": RUN},
            {"id": "db:2", "kind": "table", "label": "control.run_log", "depth": 1,
             "identity": {**RUN, "name": "run_log"}},
            {"id": "db:3", "kind": "view", "label": "control.run_vw", "depth": 2,
             "identity": {**RUN, "name": "run_vw", "object_type": "view"}},
            {"id": "symbol:4", "kind": "code", "label": "rey_lib:run.py:read", "depth": 2,
             "identity": _identity("symbol:4", "code")},
            {"id": "db:6", "kind": "code", "label": "old signature label(bigint)",
             "identity": {"schema": "control", "name": "rate", "object_type": "function",
                          "signature": "bigint"}, "depth": 1},
        ],
        "edges": [{"id": "fk:1", "kind": "foreign_key", "source": "db:2", "target": "db:1"}],
    }])
    assert held.double_click("table:run") is None
    # A newly focused object starts at its first order (#1462); this test reads both.
    assert projected_focus(held) == {"table": "run", "opened": [], "hidden_generations": [2]}
    held.focus(table="run", hidden_generations=[])
    projected = held.projection()
    assert projected["focus"] == {"table": "run", "opened": []}
    assert projected["selected"] is None
    assert {n["kind"] for n in projected["nodes"] if not n.get("parent")} == {
        "table", "view", "code"}
    assert projected["edges"][0]["target"] == "table:run"
    routine = next(n for n in projected["nodes"] if n["id"] == "db:6")
    assert routine["label"] == "control.rate"
    assert routine["identity"]["signature"] == "bigint"
    assert calls[0][1] == {"catalog": "rey_apps", "provider": "postgres",
                           "schema": "control", "table": "run", "node": None, "installation": "admin",
                           "object_type": "table", "signature": ""}
    assert {e["id"] for e in held.inspect()["elements"]} == {
        n["id"] for n in projected["nodes"] if not n.get("parent")}
    held.click("symbol:4")
    assert held.projection()["selected"] == "symbol:4"
    held.focus(**projected["path"][0]["focus"])
    assert len(held.projection()["path"]) == 1
    assert {n["kind"] for n in held.projection()["nodes"] if not n.get("parent")} <= {
        "table", "external"}


def test_a_table_map_states_its_centre_and_an_overview_none(monkeypatch) -> None:  # #1457
    held, _ = _index(monkeypatch, [{
        "root_count": 1, "root_id": "db:1",
        "nodes": [
            {"id": "db:1", "kind": "table", "label": "control.run", "depth": 0, "identity": RUN},
            {"id": "db:2", "kind": "table", "label": "control.run_log", "depth": 1,
             "identity": {**RUN, "name": "run_log"}},
            {"id": "db:3", "kind": "view", "label": "control.run_vw", "depth": 2,
             "identity": {**RUN, "name": "run_vw", "object_type": "view"}},
        ],
        "edges": [{"id": "fk:1", "kind": "foreign_key", "source": "db:2", "target": "db:1"},
                  {"id": "dep:1", "kind": "dependency", "source": "db:2", "target": "db:3"}],
    }])
    assert "center" not in held.projection()
    held.double_click("table:run")
    # Its second order shown (#1462: a newly focused object starts at its first).
    held.focus(table="run", hidden_generations=[])
    projected = held.projection()
    by_id = {n["id"]: n for n in projected["nodes"]}
    # The centre is the subject as drawn (its alias), generation 0; the rest keep theirs.
    assert projected["center"] == "table:run"
    assert by_id["table:run"]["depth"] == 0
    assert (by_id["db:2"]["depth"], by_id["db:3"]["depth"]) == (1, 2)


@pytest.mark.parametrize("count", [0, 2])
def test_an_absent_or_ambiguous_index_root_refuses_without_changing_focus(monkeypatch, count):
    held, _ = _index(monkeypatch, [{"root_count": count}])
    before = held.projection()
    with pytest.raises(AppError, match="exactly one table"):
        held.double_click("table:run")
    assert held.projection() == before


def test_no_index_connection_refuses_instead_of_showing_an_empty_neighbourhood():
    held = _schema()
    with pytest.raises(AppError, match="index connection"):
        held.double_click("table:run")
    assert held.projection()["focus"] == {"opened": []}


#: The schema table control.run, as the context read names it when it is the root.
RUN = {"schema": "control", "name": "run", "object_type": "table", "signature": ""}


def _identity(key, kind):
    """A node's identity as the governed read states it (#1482 V7): a published Python
    symbol for a symbol node, a database object of its kind otherwise."""
    number = int(key.split(":", 1)[1])
    if key.startswith("symbol:"):
        return {"code_symbol_id": number, "object_type": "function", "name": f"mod.f{number}",
                "dotted_identity": f"pkg.mod.f{number}", "repository_key": "rey_lib",
                "relative_path": "pkg/mod.py", "start_line": 1}
    object_type = kind if kind in ("table", "view") else "function"
    return {"schema": "control", "name": f"{object_type}_{number}",
            "object_type": object_type, "signature": ""}


def _graph(root, nodes, identities=None):
    """A context read's answer: each node with its identity, ``identities`` where given."""
    named = identities or {}
    return {"root_count": 1, "root_id": root,
            "nodes": [{"id": key, "kind": kind, "label": key,
                       "identity": named.get(key) or _identity(key, kind)} for key, kind in nodes],
            "edges": []}


@pytest.mark.parametrize("kind,signature", [("view", ""), ("function", "integer"), ("procedure", "bigint")])
def test_initial_view_or_routine_focus_uses_exact_identity_and_existing_breadcrumbs(monkeypatch, kind, signature):
    rows = [_graph("db:80", [("db:80", "view" if kind == "view" else "code"), ("symbol:4", "code")],
                   {"db:80": {"schema": "control", "name": "named_object",
                              "object_type": kind, "signature": signature}})]
    held, calls = _index(monkeypatch, rows)
    identity = {"name": "named_object", "object_type": kind, "signature": signature}
    # The schema holds the object, and -- for a routine -- an overload of it (#1441). A
    # view has no signature, so it has no overload to tell apart.
    held._schema = _holding(held._schema, kind, [signature] if kind == "view" else [signature, "text"])

    held.focus(object=identity)
    projected = held.projection()
    # A newly focused object starts at its first order (#1462).
    assert projected["focus"] == {"opened": [], "object": identity, "hidden_generations": [2]}
    assert projected["path"][-1]["value"] == "db:80"
    assert calls[-1][1] == {"catalog": "rey_apps", "provider": "postgres", "schema": "control",
                             "table": "named_object", "node": None, "installation": "admin",
                             "object_type": kind, "signature": signature}
    object_focus = projected["path"][-1]["focus"]
    assert {node["id"] for node in projected["nodes"] if not node.get("parent")} == {
        "db:80", "symbol:4"}
    rows[:] = [_graph("symbol:4", [("symbol:4", "code")])]
    held.double_click("symbol:4")
    rows[:] = [_graph("db:80", [("db:80", "code")],
                      {"db:80": {"schema": "control", "name": "named_object",
                                "object_type": kind, "signature": signature}})]
    held.focus(**object_focus)
    assert held.projection()["focus"]["object"] == identity
    held.focus(opened=[])
    assert [step["value"] for step in held.projection()["path"]] == ["schema"]


def test_an_unknown_routine_overload_refuses_before_reading_or_changing_focus(monkeypatch):
    held, calls = _index(monkeypatch, [])
    held._schema = _holding(held._schema, "function", ["integer"], name="rate")
    before = held.projection()
    with pytest.raises(AppError, match="matching view or routine"):
        held.focus(object={"name": "rate", "object_type": "function", "signature": "text"})
    assert held.projection() == before
    assert not calls


def test_double_clicks_continue_from_view_to_code_and_breadcrumbs_keep_the_path(monkeypatch):
    rows = [_graph("db:1", [("db:1", "table"), ("db:3", "view")], {"db:1": RUN})]
    held, calls = _index(monkeypatch, rows)
    held.double_click("table:run")

    rows[:] = [_graph("db:3", [("db:3", "view"), ("symbol:4", "code")])]
    held.double_click("db:3")
    assert calls[-1][1]["node"] == "db:3"
    assert calls[-1][1]["table"] is None
    assert held.projection()["selected"] is None
    view_focus = held.projection()["path"][-1]["focus"]

    rows[:] = [_graph("symbol:4", [("symbol:4", "code"), ("symbol:5", "code")])]
    held.double_click("symbol:4")
    assert calls[-1][1]["node"] == "symbol:4"
    assert [p["value"] for p in held.projection()["path"]] == [
        "schema", "table:run", "db:3", "symbol:4"]

    rows[:] = [_graph("symbol:5", [("symbol:5", "code")])]
    held.double_click("symbol:5")
    # The view is no longer displayed; its existing breadcrumb still navigates back.
    rows[:] = [_graph("db:3", [("db:3", "view"), ("symbol:4", "code")])]
    held.focus(**view_focus)
    assert [p["value"] for p in held.projection()["path"]] == ["schema", "table:run", "db:3"]
    held.focus(opened=[])
    assert [p["value"] for p in held.projection()["path"]] == ["schema"]


def test_a_related_table_can_be_the_next_root(monkeypatch):
    rows = [_graph("db:1", [("db:1", "table"), ("db:2", "table")], {"db:1": RUN})]
    held, calls = _index(monkeypatch, rows)
    held.double_click("table:run")
    rows[:] = [_graph("db:2", [("db:2", "table"), ("db:8", "view")])]
    held.double_click("db:2")
    assert calls[-1][1]["node"] == "db:2"
    assert held.projection()["selected"] is None
    assert held.projection()["focus"]["node"] == "db:2"


def test_a_known_external_table_uses_its_own_schema_identity(monkeypatch):
    rows = [_graph("db:9", [("db:9", "table")], {"db:9": {
        "schema": "code", "name": "installation", "object_type": "table",
        "signature": ""}})]
    held, calls = _index(monkeypatch, rows)
    held.double_click("external:code.installation")
    assert calls[-1][1]["schema"] == "code"
    assert calls[-1][1]["table"] == "installation"
    assert calls[-1][1]["node"] is None
    assert held.projection()["selected"] is None


def test_an_unseen_node_cannot_be_used_to_jump_to_arbitrary_index_objects(monkeypatch):
    held, calls = _index(monkeypatch, [])
    before = held.projection()
    with pytest.raises(AppError, match="holds no indexed node"):
        held.focus(node="symbol:999")
    assert calls == []
    assert held.projection() == before


@pytest.mark.parametrize("kind", ["table", "view", "function", "procedure"])
def test_right_click_returns_the_standard_database_opening_without_moving_focus(monkeypatch, kind):
    rows = [_graph("db:1", [("db:1", "table")], {"db:1": RUN})]
    rows[0]["nodes"].append({
        "id": "db:9", "kind": kind if kind in ("table", "view") else "code",
        "identity": {"schema": "other", "name": "named_object", "object_type": kind,
                     "signature": "integer" if kind in ("function", "procedure") else ""},
    })
    held, calls = _index(monkeypatch, rows)
    held.double_click("table:run")
    before = held.projection()
    expected = {"kind": "database_object", "subject_kind": kind + "s",
                "connection": held.subject["connection"], "catalog": "rey_apps",
                "schema": "other", "name": "named_object"}
    if kind in ("function", "procedure"):
        expected["signature"] = "integer"
    assert held.context_click("db:9") == {"identity": expected}
    assert held.projection() == before
    assert len(calls) == 1  # Opening is the existing opener's job; the map reads nothing again.


def test_a_node_naming_only_a_source_file_is_refused(monkeypatch):
    """The governed read names every node by a symbol or a database object; a node naming
    only a source file has no subject to hold -- refused, never skipped (#1482 V7)."""
    rows = [_graph("db:1", [("db:1", "table")], {"db:1": RUN})]
    rows[0]["nodes"].append({"id": "symbol:4", "kind": "code",
        "identity": {"repository_key": "rey_lib", "relative_path": "rey_lib/db/database_query.py"}})
    held, _ = _index(monkeypatch, rows)
    with pytest.raises(AppError, match="names no subject"):
        held.double_click("table:run")


def test_overview_table_and_external_table_use_the_same_database_opening():
    held = _schema()
    assert held.context_click("table:run") == {"identity": {
        "kind": "database_object", "subject_kind": "tables", "connection": "rey apps",
        "catalog": "rey_apps", "schema": "control", "name": "run"}}
    assert held.context_click("external:code.installation")["identity"]["schema"] == "code"


def _python_context():
    """ai.ai_instruction's neighbourhood as the #1461 read states it: a Python class
    (Control) whose member calls a routine, and a function that belongs to no class.
    Each member row carries its published symbol, as the read states it (#1561)."""
    python = {"repository_key": "rey_lib", "relative_path": "rey_lib/control/control.py"}
    return _with_published_members([{
        "root_count": 1, "root_id": "db:1",
        "nodes": [
            {"id": "db:1", "kind": "table", "label": "control.run", "depth": 0,
             "identity": {"schema": "control", "name": "run", "object_type": "table",
                          "signature": ""}},
            {"id": "db:2", "kind": "code", "depth": 1, "identity": {
                "schema": "ai", "name": "f_ai_instruction_get", "object_type": "function",
                "signature": ""}},
            {"id": "symbol:10", "kind": "code", "depth": 2, "label": "rey_lib.control.control.Control",
             "identity": {**python, "code_symbol_id": 10, "object_type": "class",
                          "name": "Control",
                          "dotted_identity": "rey_lib.control.control.Control", "start_line": 30},
             "members": [
                 {"id": f"symbol:{key}", "code_symbol_id": key, "name": name,
                  "member_kind": kind, "ordinal": line, "is_public": True,
                  "qualified_name": f"Control.{name}",
                  "dotted_identity": f"rey_lib.control.control.Control.{name}"}
                 for key, name, kind, line in ((11, "ai_instructions", "method", 40),
                                               (12, "ai_settings", "method", 52),
                                               (13, "run_log", "variable", 60))]},
            {"id": "symbol:20", "kind": "code", "depth": 2, "label": "rey_lib.ai.load.load_instructions",
             "identity": {**python, "code_symbol_id": 20, "object_type": "function",
                          "name": "load_instructions",
                          "dotted_identity": "rey_lib.ai.load.load_instructions", "start_line": 12}},
        ],
        "edges": [
            {"id": "reference:1", "kind": "select", "source": "db:2", "target": "db:1"},
            {"id": "bridge:1:2", "kind": "invoke", "source": "symbol:10", "target": "db:2",
             "from_member": "symbol:11"},
            {"id": "call:1", "kind": "call", "source": "symbol:20", "target": "symbol:10",
             "to_member": "symbol:12"},
        ],
    }])


def _with_published_members(rows):
    """The read's ``rows``, each class's member rows carrying their published symbols --
    code.f_index_object's facts by its names, as the context read states them (#1561)."""
    for node in (node for row in rows for node in row.get("nodes") or []):
        for member in node.get("members") or []:
            member.update(_published_member(node, member))
    return rows


def test_a_python_class_is_a_collapsed_panel_its_lines_ending_at_their_member_rows(monkeypatch) -> None:  # #1461
    held, _ = _index(monkeypatch, _python_context())
    # The fixture's schema is control: its run table stands for the read's root here.
    # Control and the function are the second order: shown (#1462 starts at the first).
    held.double_click("table:run")
    held.focus(table="run", hidden_generations=[])
    nodes = {n["id"]: n for n in held.projection()["nodes"]}
    edges = {e["id"]: e for e in held.projection()["edges"]}
    # The class: a panel, collapsed -- its own name, its dotted identity on hover (#1654),
    # its kind.
    control = nodes["symbol:10"]
    assert (control["expandable"], control["expanded"]) == (True, False)
    assert (control["title"], control["object_type"]) == ("Control", "class")
    assert control["hint"].split("\n")[0] == "rey_lib.control.control.Control"
    assert "toggle:symbol:10" in _actions(nodes)
    # Collapsed, it shows only the members its drawn lines name (#1560): a relationship
    # map, not a class inventory -- run_log, on no line, is not shown.
    assert sorted(n["id"] for n in nodes.values()
                  if n.get("parent") == "symbol:10" and n["kind"] == "column") == [
        "symbol:11", "symbol:12"]
    # Each line ends at its member. The line to the procedure runs through that
    # relationship's CALL pill (#1477).
    assert edges["bridge:1:2:to-pill"]["source"] == "symbol:11"
    assert (nodes["pill:bridge:1:2"]["label"], nodes["pill:bridge:1:2"]["role"]) == (
        "CALL", "relationship")
    assert edges["call:1"]["target"] == "symbol:12"
    # The function that belongs to no class: its own panel, no members to open.
    assert nodes["symbol:20"]["expandable"] is True
    assert "toggle:symbol:20" not in _actions(nodes)
    assert nodes["symbol:20"]["title"] == "load_instructions"
    assert nodes["symbol:20"]["hint"].split("\n")[0] == "rey_lib.ai.load.load_instructions"
    # No node is a source file.
    assert not any(n.get("role") == "file" for n in nodes.values())

    # Expanded: its members as rows, in the read's order; each line at its member's row.
    held.click("toggle:symbol:10")
    nodes = {n["id"]: n for n in held.projection()["nodes"]}
    edges = {e["id"]: e for e in held.projection()["edges"]}
    rows = sorted((n for n in nodes.values() if n.get("parent") == "symbol:10" and n["kind"] == "column"),
                  key=lambda n: n["ordinal"])
    assert [(r["id"], r["label"], r["member_kind"]) for r in rows] == [
        ("symbol:11", "ai_instructions", "method"), ("symbol:12", "ai_settings", "method"),
        ("symbol:13", "run_log", "variable")]
    assert edges["bridge:1:2:to-pill"]["source"] == "symbol:11"
    assert edges["call:1"]["target"] == "symbol:12"


def test_repeated_lines_to_a_collapsed_class_are_one_count_pill(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """#1719: two lines from a function into a collapsed class are one line through a pill
    stating their count; pressing the pill is a selection."""
    context = _python_context()
    # A second call from the function into the class: two lines between the two boxes.
    context[0]["edges"].append({"id": "call:2", "kind": "call", "source": "symbol:20",
                                "target": "symbol:10", "to_member": "symbol:11"})
    held, _ = _index(monkeypatch, context)
    held.double_click("table:run")
    held.focus(table="run", hidden_generations=[])
    projected = held.projection()
    nodes = {n["id"]: n for n in projected["nodes"]}
    pill = nodes["pill:lines:symbol:20>symbol:10"]
    assert (pill["kind"], pill["label"]) == ("transform", "2")
    assert not {"call:1", "call:2"} & {e["id"] for e in projected["edges"]}
    # The count pill is the map's own drawing: pressing it is a selection, never refused.
    held.click("pill:lines:symbol:20>symbol:10")
    assert held.projection()["nodes"]


def test_a_member_shown_for_its_line_goes_when_its_line_is_hidden(monkeypatch) -> None:  # #1560
    """A collapsed class's member row is there for its drawn lines: hide the only line
    to ai_settings and its row goes; ai_instructions, still on a line, stays."""
    held, _ = _index(monkeypatch, _python_context())
    held.double_click("table:run")
    held.focus(table="run", hidden_generations=[])
    held.projection()

    held.click("links:symbol:20")
    nodes = {n["id"]: n for n in held.projection()["nodes"]}

    assert "call:1" not in {e["id"] for e in held.projection()["edges"]}
    assert sorted(n["id"] for n in nodes.values()
                  if n.get("parent") == "symbol:10" and n["kind"] == "column") == ["symbol:11"]


def _method_context():
    """The #1461 read with calls between Control's own methods (#1561): ai_instructions
    calls the private _read, ai_settings calls ai_instructions; ai_settings also invokes
    the run table, and the function no class owns does too."""
    rows = deepcopy(_python_context())
    control = next(node for node in rows[0]["nodes"] if node["id"] == "symbol:10")
    control["members"].append({
        "id": "symbol:14", "code_symbol_id": 14, "name": "_read", "member_kind": "method",
        "ordinal": 70, "is_public": False, "qualified_name": "Control._read",
        "dotted_identity": "rey_lib.control.control.Control._read"})
    control["members"][-1].update(_published_member(control, control["members"][-1]))
    rows[0]["edges"] += [
        {"id": "call:2", "kind": "call", "source": "symbol:10", "target": "symbol:10",
         "from_member": "symbol:11", "to_member": "symbol:14"},
        {"id": "call:3", "kind": "call", "source": "symbol:10", "target": "symbol:10",
         "from_member": "symbol:12", "to_member": "symbol:11"},
        {"id": "bridge:3:1", "kind": "invoke", "source": "symbol:10", "target": "db:1",
         "from_member": "symbol:12"},
        {"id": "bridge:4:1", "kind": "invoke", "source": "symbol:20", "target": "db:1"}]
    return rows


def _method_map(monkeypatch, hidden_generations):
    """The #1561 read's map, focused on its table with ``hidden_generations`` hidden."""
    held, _ = _index(monkeypatch, _method_context())
    held.double_click("table:run")
    held.focus(table="run", hidden_generations=hidden_generations)
    held.projection()
    return held


def _drawn(held):
    """The projection's nodes and the ends of each of its lines, by id."""
    screen = held.projection()
    return ({node["id"]: node for node in screen["nodes"]},
            {edge["id"]: (edge["source"], edge["target"]) for edge in screen["edges"]})


def _actions(nodes):
    """Every action a box or a row declares (#1646), by its id, with its owner."""
    return {action["id"]: {**action, "owner": node_id}
            for node_id, node in nodes.items() for action in node.get("actions") or []}


def test_each_method_row_is_its_own_mapped_method_owned_by_its_class(monkeypatch) -> None:
    """Every method row resolves to its own MapMethod by its published identity, owned by
    its class; a member the index publishes as no method keeps its row, unheld (#1562)."""
    held = _method_map(monkeypatch, [])
    for row, symbol in (("symbol:11", 11), ("symbol:12", 12), ("symbol:14", 14)):
        method = held.object_named(row)
        assert isinstance(method, MapMethod)
        assert (method.map_identity, method.owner_code_symbol_id) == (
            IndexIdentity(CODE_SYMBOL, symbol), 10)
    assert held.object_named("symbol:11") is not held.object_named("symbol:12")
    assert not held.holds_object("symbol:13")
    held.click("toggle:symbol:10")
    nodes, _ = _drawn(held)
    assert "symbol:13" in nodes
    assert {"neighbours:symbol:11", "neighbours:symbol:12"} <= set(_actions(nodes))
    assert "neighbours:symbol:13" not in _actions(nodes)


def test_the_map_reads_no_method_on_its_own(monkeypatch) -> None:
    """Every method is built from the context read's own row: the index is asked for no
    member, whatever the map draws or presses (#1561)."""
    held = _method_map(monkeypatch, [])
    held.click("toggle:symbol:10")
    held.click("neighbours:symbol:12")
    held.projection()
    assert not {11, 12, 13, 14} & set(held._control.symbols_read)
    assert held.object_named("symbol:12").outgoing == ()


def test_a_method_rows_circle_is_the_header_circle_at_its_row(monkeypatch) -> None:
    """The class header's circle action, beside the method's own row: the button alone,
    no pill round it (the user, 2026-11-22)."""
    held = _method_map(monkeypatch, [])
    nodes, _ = _drawn(held)
    actions = _actions(nodes)
    circle = actions["neighbours:symbol:11"]
    # The row's own action: the Console map box draws it beside the row, alone (#1646).
    assert (circle["kind"], circle["owner"], circle["action_id"], circle["pressed"]) == (
        "neighbours", "symbol:11", "toggle_immediate_relations", False)
    assert [one["id"] for one in nodes["symbol:11"]["actions"]] == ["neighbours:symbol:11"]
    assert actions["neighbours:symbol:10"]["owner"] == "symbol:10"


def test_calls_inside_a_class_show_only_while_one_of_their_methods_is_pressed(monkeypatch) -> None:
    """Hidden by default; either end's circle shows it at its two rows; a private method
    shows in its expanded class only for such a drawn line."""
    held = _method_map(monkeypatch, [])
    nodes, edges = _drawn(held)
    assert not {"call:2", "call:3"} & set(edges)
    held.click("toggle:symbol:10")
    nodes, _ = _drawn(held)
    assert "symbol:14" not in nodes
    held.click("toggle:symbol:10")

    held.click("neighbours:symbol:11")
    nodes, edges = _drawn(held)
    assert (edges["call:2"], edges["call:3"]) == (("symbol:11", "symbol:14"),
                                                  ("symbol:12", "symbol:11"))
    assert nodes["symbol:14"]["parent"] == "symbol:10"
    held.click("neighbours:symbol:11")
    held.click("neighbours:symbol:12")
    _, edges = _drawn(held)
    assert edges["call:3"] == ("symbol:12", "symbol:11")
    assert "call:2" not in edges


def test_a_circle_reveals_first_order_only(monkeypatch) -> None:
    """A header circle shows its immediate neighbours beyond the generation limit with the
    lines to it alone; a revealed object neither expands nor shows its other lines."""
    held = _method_map(monkeypatch, [2])
    nodes, _ = _drawn(held)
    assert not {"symbol:10", "symbol:20"} & set(nodes)

    held.click("neighbours:db:2")
    nodes, edges = _drawn(held)
    assert "symbol:10" in nodes and "symbol:20" not in nodes
    assert nodes["symbol:10"]["expanded"] is False
    assert edges["bridge:1:2:to-pill"] == ("symbol:11", "pill:bridge:1:2")
    assert "bridge:3:1" not in edges
    # Its member shown only for the line now hidden goes with that line (#1560).
    assert "symbol:12" not in nodes


def test_a_method_circle_reveals_its_own_first_order_beyond_the_generations(monkeypatch) -> None:
    """A method's circle shows its own immediate connections -- beyond the generation
    limit, its calls inside its class among them -- and none of the revealed objects'."""
    held = _method_map(monkeypatch, [2])
    held.click("neighbours:db:2")
    held.click("toggle:symbol:10")
    held.click("neighbours:symbol:12")
    nodes, edges = _drawn(held)
    assert "symbol:20" in nodes
    assert edges["call:1"] == ("symbol:20", "symbol:12")
    assert edges["bridge:3:1"] == ("symbol:12", "table:run")
    assert edges["call:3"] == ("symbol:12", "symbol:11")
    # The function it revealed shows none of its own other lines: second order is not.
    assert "bridge:4:1" not in edges
    # Nor does the private method a call of ai_instructions reaches: only 12's are.
    assert "call:2" not in edges


def test_circles_union_and_each_takes_back_only_its_own(monkeypatch) -> None:
    """Two circles show the union of what each reveals; turning one off keeps what the
    other still requires."""
    held = _method_map(monkeypatch, [2])
    held.click("neighbours:db:2")
    held.click("neighbours:table:run")
    _, edges = _drawn(held)
    assert {"bridge:1:2:to-pill", "bridge:3:1", "bridge:4:1"} <= set(edges)

    held.click("neighbours:db:2")
    nodes, edges = _drawn(held)
    assert {"symbol:10", "symbol:20"} <= set(nodes)
    assert {"bridge:3:1", "bridge:4:1"} <= set(edges)
    assert "bridge:1:2:to-pill" not in edges


def test_class_and_method_circles_are_independent(monkeypatch) -> None:
    """Pressing a method's circle leaves its class's circle as it was, and the reverse;
    each is saved in the focus by its own name."""
    held = _method_map(monkeypatch, [])
    held.click("neighbours:symbol:12")
    nodes, _ = _drawn(held)
    actions = _actions(nodes)
    assert (actions["neighbours:symbol:12"]["pressed"], actions["neighbours:symbol:10"]["pressed"],
            actions["neighbours:symbol:11"]["pressed"]) == (True, False, False)
    held.click("neighbours:symbol:10")
    nodes, _ = _drawn(held)
    actions = _actions(nodes)
    assert (actions["neighbours:symbol:12"]["pressed"], actions["neighbours:symbol:10"]["pressed"],
            actions["neighbours:symbol:11"]["pressed"]) == (True, True, False)
    assert held.current_focus["shown_neighbours"] == ["symbol:12", "symbol:10"]


def test_a_saved_method_circle_is_restored_and_an_unheld_member_refused(monkeypatch) -> None:
    """A focus naming a method's circle restores it; a member held as no map object, or
    a method in another saved-state list, is no object the screen draws."""
    held = _method_map(monkeypatch, [])
    held.focus(table="run", hidden_generations=[], shown_neighbours=["symbol:12"])
    nodes, _ = _drawn(held)
    assert _actions(nodes)["neighbours:symbol:12"]["pressed"] is True
    with pytest.raises(ConfigError):
        held.focus(table="run", shown_neighbours=["symbol:13"])
    with pytest.raises(ConfigError):
        held.focus(table="run", hidden_connections=["symbol:12"])


def test_a_circle_reads_its_objects_first_generation_beyond_the_screen(monkeypatch) -> None:
    """A method's circle requests its object's relations, all of them, one generation
    (#1571): a caller the screen's read never reached is read when pressed, drawn with
    its line to the method's row and none of its own other lines; released, it goes."""
    held = _method_map(monkeypatch, [])
    python = {"repository_key": "rey_lib", "relative_path": "rey_lib/runner.py"}

    def symbol(number, name):
        return {"id": f"symbol:{number}", "kind": "code", "label": f"rey_lib.runner.{name}",
                "identity": {**python, "code_symbol_id": number, "object_type": "function",
                             "name": name, "dotted_identity": f"rey_lib.runner.{name}",
                             "start_line": 1}}
    control = next(node for node in _method_context()[0]["nodes"] if node["id"] == "symbol:10")
    # Control's own read: its caller run, and run's call of report -- second order to it.
    rooted = [{"root_count": 1, "root_id": "symbol:10",
               "nodes": [{**control, "depth": 0}, {**symbol(30, "run"), "depth": 1},
                         {**symbol(31, "report"), "depth": 2}],
               "edges": [{"id": "call:9", "kind": "call", "source": "symbol:30",
                          "target": "symbol:10", "to_member": "symbol:12"},
                         {"id": "call:10", "kind": "call", "source": "symbol:30",
                          "target": "symbol:31"}]}]
    screen = held._control.object_map_table_context
    reads = []

    def object_map_table_context(*args):
        reads.append(args[4])
        return rooted if args[4] == "symbol:10" else screen(*args)
    published = held._control.index_object
    held._control.object_map_table_context = object_map_table_context
    held._control.index_object = lambda number: (
        _published(symbol(number, {30: "run", 31: "report"}[number]))
        if number in (30, 31) else published(number))

    nodes, _ = _drawn(held)
    assert "symbol:30" not in nodes

    held.click("neighbours:symbol:12")
    nodes, edges = _drawn(held)
    assert reads == ["symbol:10"]
    assert edges["call:9"] == ("symbol:30", "symbol:12")
    assert "symbol:31" not in nodes and "call:10" not in edges
    held.projection()
    assert reads == ["symbol:10"]

    held.click("neighbours:symbol:12")
    nodes, edges = _drawn(held)
    assert "symbol:30" not in nodes and "call:9" not in edges


def _python_member_map(monkeypatch):
    """The #1461 map focused on its table, Control expanded to its member rows."""
    held, _ = _index(monkeypatch, _python_context())
    held._control.object_map_column_lineage = lambda *_: {
        "columns": [], "transforms": [], "edges": [], "upstream": [], "downstream": []}
    held.double_click("table:run")
    held.focus(table="run", hidden_generations=[])
    held.projection()
    held.click("toggle:symbol:10")
    held.projection()
    return held


def test_a_clicked_member_row_lights_its_own_lines_and_what_they_reach(monkeypatch) -> None:  # #1464
    held = _python_member_map(monkeypatch)
    held.click("symbol:11")
    screen = held.projection()
    nodes = {n["id"]: n for n in screen["nodes"]}
    edges = {e["id"]: e for e in screen["edges"]}
    assert screen["selected"] == "symbol:11"
    # ai_instructions invokes the routine: its line -- through the relationship's
    # pill (#1477) -- and the routine are its first order.
    assert edges["bridge:1:2:to-pill"]["highlight"] == ["first"]
    assert edges["bridge:1:2:to-pill"]["highlight"] == ["first"]
    assert nodes["pill:bridge:1:2"]["highlight"] == ["first"]
    assert nodes["db:2"]["highlight"] == ["first"]
    # ai_settings' caller is not ai_instructions': its line stays unlit.
    assert edges["call:1"]["highlight"] == []


def test_a_member_row_opens_at_its_definition_and_explains_as_itself(monkeypatch) -> None:  # #1464
    held = _python_member_map(monkeypatch)
    opening = {"identity": {"kind": "configured_file", "root": "{apps}",
                            "relative_path": "rey_lib/rey_lib/control/control.py"},
               "focus": {"line": 40}}
    # Right-click: the member's file, at the member's own line, as the read states it.
    assert held.context_click("symbol:11") == opening
    assert held.context_click("symbol:12")["focus"] == {"line": 52}
    # Cmd-click: the member itself, as the read names it, explained from this map.
    assert held.explain_member("symbol:11") == {
        "member": "symbol:11", "object_type": "method", "name": "Control.ai_instructions",
        "dotted_identity": "rey_lib.control.control.Control.ai_instructions",
        "repository_key": "rey_lib", "relative_path": "rey_lib/control/control.py",
        "start_line": 40}
    assert held.projection()["selected"] == "symbol:11"


def test_the_maps_own_read_states_the_member_an_explain_selected(monkeypatch) -> None:  # #1464
    held = _python_member_map(monkeypatch)
    held.explain_member("symbol:12")
    # What the explaining AI reads the map through: the member, exactly.
    inspected = held.inspect()
    assert inspected["selected"] == "symbol:12"
    assert inspected["selected_member"] == {
        "object_type": "method", "name": "Control.ai_settings",
        "dotted_identity": "rey_lib.control.control.Control.ai_settings",
        "repository_key": "rey_lib", "relative_path": "rey_lib/control/control.py",
        "start_line": 52}
    # An object selected states no member.
    held.click("symbol:20")
    assert held.inspect()["selected"] == "symbol:20"
    assert "selected_member" not in held.inspect()


def test_a_python_header_opens_at_its_definition(monkeypatch) -> None:  # #1464
    held = _python_member_map(monkeypatch)
    # The class and the standalone function: each its file, at its own definition line.
    assert held.context_click("symbol:10") == {
        "identity": {"kind": "configured_file", "root": "{apps}",
                     "relative_path": "rey_lib/rey_lib/control/control.py"},
        "focus": {"line": 30}}
    assert held.context_click("symbol:20")["focus"] == {"line": 12}
    # Cmd-click on a header is no member: it explains what the right-click opens, as before.
    assert held.explain_member("symbol:10") is None


def test_a_database_object_expands_beside_python_objects(monkeypatch) -> None:  # #1463
    held, _ = _index(monkeypatch, _python_context())
    opened = []

    def column_lineage(catalog, provider, identities, selected):
        """The column lineage read: the database objects asked for, nothing found."""
        opened.extend(identities)
        return {"columns": [], "transforms": [], "edges": [], "upstream": [], "downstream": []}

    held._control.object_map_column_lineage = column_lineage
    held.double_click("table:run")
    held.focus(table="run", hidden_generations=[])
    held.projection()
    # The routine expanded, with the Python class and function drawn beside it.
    held.click("toggle:db:2")
    nodes = {n["id"]: n for n in held.projection()["nodes"]}
    assert nodes["db:2"]["expanded"] is True
    assert {"symbol:10", "symbol:20"} <= set(nodes)
    # The lineage is asked of the database objects only.
    assert ("ai", "f_ai_instruction_get", "function") in opened
    assert not any(name in ("Control", "load_instructions") for _, name, _ in opened)


@pytest.mark.parametrize("kind", ["code", "database"])
def test_both_maps_select_on_single_drill_on_double_and_open_on_right(monkeypatch, kind):
    from tests.test_object_map import _architecture

    if kind == "code":
        held = _architecture()
        held.focus(level="area", area_id=10)
        node = "claim:1"
    else:
        held, _ = _index(monkeypatch, [_graph("db:1", [("db:1", "table")], {"db:1": RUN})])
        node = "table:run"
    before = dict(held.projection()["focus"])
    assert held.click(node) is None
    assert held.projection()["selected"] == node
    assert held.projection()["focus"] == before
    assert held.double_click(node) is None
    assert held.projection()["focus"] != before
    focused = held.projection()
    assert "identity" in held.context_click(node)
    assert held.projection() == focused
