"""#1773: the code index's structure as the estate -- repositories opening in place to their
packages, modules and symbols; dependencies between what is drawn, counted by kind, never
twice; a container's facts and a dependency's relationships as its details."""

from __future__ import annotations

from typing import Any

from rey_lib.inferred_architecture import ObjectMap
from rey_lib.inferred_architecture.object_map import STRUCTURE_PROJECTION
from tests.test_object_map import READ


def _row(parent: str, node_id: str, kind: str, label: str, children: int, **facts: Any) -> dict[str, Any]:
    """One row of code.f_object_map_structure_children."""
    return {"parent_id": parent, "node_id": node_id, "node_kind": kind, "label": label,
            "repository_key": facts.get("repository_key", "a"), "relative_path": facts.get("path", ""),
            "code_file_id": facts.get("code_file_id"), "code_symbol_id": facts.get("code_symbol_id"),
            "dotted_identity": None, "start_line": None, "language": None, "is_test": False,
            "child_count": children, "symbol_count": facts.get("symbols", 0),
            "resolved_count": facts.get("resolved", 0), "unresolved_count": facts.get("unresolved", 0)}


CHILDREN = {
    "": [_row("", "repository:a", "repository", "a", 2, symbols=3, resolved=4, unresolved=9),
         _row("", "repository:b", "repository", "b", 1, repository_key="b")],
    "repository:a": [_row("repository:a", "package:a/pkg", "package", "pkg", 1, path="pkg"),
                     _row("repository:a", "module:1", "module", "main.py", 0, path="main.py",
                          code_file_id=1)],
    "package:a/pkg": [_row("package:a/pkg", "module:2", "module", "core.py", 1, path="pkg/core.py",
                           code_file_id=2)],
}
# The index's resolved relationships, by their ends' drawn objects at each depth.
LINKS = {
    "repository:a": [("repository:a", "repository:b", "call", 3), ("repository:a", "repository:b", "import", 1)],
    "package:a/pkg": [("package:a/pkg", "repository:b", "call", 2)],
    "module:1": [("module:1", "repository:b", "call", 1), ("module:1", "repository:b", "import", 1)],
}


# The canonical claims (Phase 5): each owner's containment, innermost first; None, not indexed.
CLAIMS = [
    {"object_key": "core", "outcome": "supported", "responsibility": "the core",
     "outcome_reason": "seam found", "owner": "a/pkg/core.py",
     "chain": ["module:2", "package:a/pkg", "repository:a"]},
    {"object_key": "entry", "outcome": "contradicted", "responsibility": "the entry",
     "outcome_reason": "seam member missing", "owner": "a/main.py",
     "chain": ["module:1", "repository:a"]},
    {"object_key": "ghost", "outcome": "contradicted", "responsibility": "gone",
     "outcome_reason": "owner not indexed", "owner": "x.y", "chain": None},
]
# The application built from repository a, as code.f_object_map_application states it.
APPLICATION = [
    {"item_kind": "application", "ordinal": 0, "name": "app_a", "description": "does a",
     "detail": "A"},
    {"item_kind": "operation", "ordinal": 1, "name": "load", "description": "loads", "detail": None},
    {"item_kind": "installation", "ordinal": 1, "name": "local", "description": None, "detail": None},
    {"item_kind": "workflow", "ordinal": None, "name": "nightly", "description": "runs",
     "detail": "local"},
    {"item_kind": "ai_task", "ordinal": 1, "name": "explain", "description": "explains",
     "detail": "query.statement"},
]


class _Control:
    """The governed structure reads, answered from the fixtures above."""

    def __init__(self) -> None:
        self.reads: list[tuple[str, Any]] = []

    def object_map_structure_children(self, containers: list[str], include_tests: bool) -> list[dict[str, Any]]:
        self.reads.append(("children", list(containers)))
        return [dict(row) for container in containers for row in CHILDREN.get(container, [])]

    def object_map_structure_links(self, nodes: list[str], include_tests: bool,
                                   evidence: dict[str, str] | None = None) -> list[dict[str, Any]]:
        self.reads.append(("links", list(nodes)))
        rows = [{"source_node_id": s, "target_node_id": t, "edge_kind": k, "relationship_count": n}
                for node in nodes for s, t, k, n in LINKS.get(node, [])]
        if evidence is None:
            return rows
        return [{"edge_kind": row["edge_kind"], "source_identity": "a.f", "target_identity": "b.g",
                 "repository_key": "a", "relative_path": "main.py", "source_line": at}
                for row in rows if (row["source_node_id"], row["target_node_id"])
                == (evidence["source"], evidence["target"])
                for at in range(row["relationship_count"])]

    def object_map_structure_governance(self, nodes: list[str], include_tests: bool,
                                        evidence: str | None = None) -> list[dict[str, Any]]:
        self.reads.append(("governance", list(nodes)))
        # Each claim at the most specific drawn object holding its owner; unindexed at ''.
        placed = [(next((one for one in claim["chain"] if one in nodes), None)
                   if claim["chain"] else "", claim) for claim in CLAIMS]
        if evidence is not None:
            return [{**claim, "node_id": at} for at, claim in placed if at == evidence]
        counts: dict[tuple[str, str], int] = {}
        for at, claim in placed:
            if at:
                counts[(at, claim["outcome"])] = counts.get((at, claim["outcome"]), 0) + 1
        return [{"node_id": at, "outcome": outcome, "claim_count": count}
                for (at, outcome), count in sorted(counts.items())]

    def object_map_application(self, repository_key: str | None) -> list[dict[str, Any]]:
        self.reads.append(("application", repository_key))
        if repository_key is None:
            return [{"item_kind": "unresolved", "ordinal": None, "name": "app_z",
                     "description": None, "detail": "z"}]
        return [dict(row) for row in APPLICATION] if repository_key == "a" else []

    def get_application_capabilities(self, application: str,
                                     required: bool = True) -> list[dict[str, Any]]:
        self.reads.append(("capabilities", application))
        return [{"capability_key": "read_a", "description": "reads a", "access": "read"}]


def _estate() -> ObjectMap:
    return ObjectMap({"kind": "inferred_architecture", "installation": "admin"},
                     STRUCTURE_PROJECTION, {name: [dict(r) for r in rows] for name, rows in READ.items()},
                     control=_Control())


def _boxes(projected: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {node["id"]: node for node in projected["nodes"] if node.get("expandable")}


def _pills(projected: dict[str, Any]) -> dict[str, str]:
    return {node["id"]: node["label"] for node in projected["nodes"] if node["kind"] == "transform"}


def test_the_estate_is_every_repository_and_their_dependencies_counted_by_kind() -> None:
    held = _estate()
    projected = held.projection()
    assert set(_boxes(projected)) == {"repository:a", "repository:b"}
    # One line between the two, through a pill stating its counts by kind.
    assert _pills(projected) == {"pill:dep:repository:a>repository:b": "3 call · 1 import"}
    # The tab is the code map; Data Flow stays beside it.
    assert projected["readings"][:2] == ["structure", "data_flow"]
    assert projected["reading_labels"]["structure"] == "Code Map"
    # Auto-arranged by dependency level; repositories drawn as repositories.
    assert projected["arrangement"] == "levels"
    assert _boxes(projected)["repository:a"]["object_type"] == "repository"


def test_a_repository_opens_in_place_and_its_dependencies_move_to_its_children() -> None:
    held = _estate()
    toggle = next(a for a in _boxes(held.projection())["repository:a"]["actions"] if a["kind"] == "toggle")
    held.click(toggle["id"])
    projected = held.projection()
    boxes = _boxes(projected)
    # Open, it is one box -- its identity and its control -- with its children's boxes
    # inside it; no frame, no second box of its own.
    assert not [node for node in projected["nodes"] if node["kind"] == "frame"]
    assert "parent" not in boxes["repository:a"]
    assert {one: boxes[one]["parent"] for one in ("package:a/pkg", "module:1")} == {
        "package:a/pkg": "repository:a", "module:1": "repository:a"}
    assert boxes["repository:a"]["expanded"] is True
    assert "parent" not in boxes["repository:b"]
    # Its relationships are its children's now -- never counted at both levels.
    assert _pills(projected) == {
        "pill:dep:package:a/pkg>repository:b": "2 call",
        "pill:dep:module:1>repository:b": "1 call · 1 import"}
    # Collapsing restores the aggregate.
    held.click(toggle["id"])
    assert _pills(held.projection()) == {"pill:dep:repository:a>repository:b": "3 call · 1 import"}


def test_nested_frames_follow_the_containment() -> None:
    held = _estate()
    held.focus(reading="structure", opened=["repository:a", "package:a/pkg"])
    projected = held.projection()
    boxes = _boxes(projected)
    # The package's box inside the repository's; its module inside the package's box.
    assert "parent" not in boxes["repository:a"]
    assert boxes["package:a/pkg"]["parent"] == "repository:a"
    assert boxes["module:2"]["parent"] == "package:a/pkg"


def test_a_pill_is_drawn_inside_the_innermost_container_holding_both_its_ends(monkeypatch: Any) -> None:
    """A relationship's pill is a display object (#1826): between two objects inside one open
    container it is that container's; between objects no container holds both, the map's."""
    monkeypatch.setitem(LINKS, "module:1", [*LINKS["module:1"], ("module:1", "module:2", "call", 2)])
    held = _estate()
    held.focus(reading="structure", opened=["repository:a", "package:a/pkg"])
    nodes = {node["id"]: node for node in held.projection()["nodes"]}
    # main.py and pkg/core.py are both inside repository a -- core.py one level deeper.
    assert nodes["pill:dep:module:1>module:2"]["parent"] == "repository:a"
    # main.py to repository b: no container holds both.
    assert "parent" not in nodes["pill:dep:module:1>repository:b"]


def test_a_focus_names_the_open_containers_and_the_last_one_still_collapses() -> None:
    held = _estate()
    held.projection()
    held.focus(reading="structure", opened=["repository:a"])
    assert _boxes(held.projection())["repository:a"]["expanded"] is True
    toggle = next(a for a in _boxes(held.projection())["repository:a"]["actions"] if a["kind"] == "toggle")
    held.click(toggle["id"])
    assert _boxes(held.projection())["repository:a"]["expanded"] is False
    # Projected again, it stays collapsed.
    assert "package:a/pkg" not in _boxes(held.projection())


def test_an_open_container_keeps_its_state_while_its_holder_is_collapsed() -> None:
    held = _estate()
    held.focus(reading="structure", opened=["repository:a", "package:a/pkg"])
    held.projection()
    toggle = next(a for a in _boxes(held.projection())["repository:a"]["actions"] if a["kind"] == "toggle")
    held.click(toggle["id"])
    held.projection()
    held.click(toggle["id"])
    # Re-opened, the package inside it is open as it was.
    assert "module:2" in _boxes(held.projection())


def test_a_dependencys_half_line_selects_it_with_its_evidence() -> None:
    held = _estate()
    held.projection()
    held.click("dep:repository:a>repository:b:to-pill")
    rows = dict((row[0], row[1]) for row in held.projection()["details"]["rows"])
    assert rows["Relationships"] == 4


def test_test_code_is_a_whole_view_toggle() -> None:
    held = _estate()
    actions = held.projection()["actions"]
    toggle = next(one for one in actions if one["role"]["on"] == "test_code")
    # Not drawn: the toggle shows it; its command reads the structure again with it.
    assert toggle["role"]["act"] == "show"
    held.focus(**toggle["command"]["focus"])
    held.projection()
    again = next(one for one in held.projection()["actions"] if one["role"]["on"] == "test_code")
    assert again["role"]["act"] == "hide"


def test_another_readings_open_names_are_kept_once_and_never_read_as_containers() -> None:
    held = _estate()
    held.projection()
    # A focus naming a container and a name no container is (another reading's).
    held.focus(reading="structure", opened=["repository:a", "area:10"])
    projected = held.projection()
    assert _boxes(projected)["repository:a"]["expanded"] is True
    toggle = next(one for one in projected["actions"] if one["role"]["on"] == "test_code")
    opened = toggle["command"]["focus"].get("opened") or []
    assert opened.count("repository:a") == 1 and opened.count("area:10") <= 1


def test_an_open_container_inside_a_collapsed_one_draws_nothing() -> None:
    held = _estate()
    held.focus(reading="structure", opened=["package:a/pkg"])
    assert "module:2" not in _boxes(held.projection())


def _bars(projected: dict[str, Any]) -> dict[str, dict[str, int]]:
    return {one: box["evaluation"] for one, box in _boxes(projected).items() if "evaluation" in box}


def test_governance_is_counted_once_at_the_owning_object_collapsed_and_open() -> None:
    held = _estate()
    # Collapsed: the repository holds both its indexed claims; the unindexed one is no box's.
    assert _bars(held.projection()) == {"repository:a": {"contradicted": 1, "supported": 1}}
    held.focus(reading="structure", opened=["repository:a"])
    # Open: each claim at the child holding it, none left on the repository itself.
    assert _bars(held.projection()) == {"package:a/pkg": {"supported": 1},
                                        "module:1": {"contradicted": 1}}
    held.focus(reading="structure", opened=["repository:a", "package:a/pkg"])
    assert _bars(held.projection()) == {"module:2": {"supported": 1},
                                        "module:1": {"contradicted": 1}}


def test_a_repositorys_details_state_its_application_and_its_claims() -> None:
    held = _estate()
    held.projection()
    held.click("repository:a")
    rows = held.projection()["details"]["rows"]
    named = dict((row[0], row[1]) for row in rows)
    assert (named["Application"], named["Label"], named["Description"]) == ("app_a", "A", "does a")
    assert (named["Operations"], named["Capabilities"], named["Installations"],
            named["Workflows"], named["AI tasks"]) == (1, 1, 1, 1, 1)
    assert named["  read_a"] == "reads a — read"
    assert named["Governance"] == "1 contradicted · 1 supported"
    assert "seam member missing" in named["  contradicted: entry"]


def test_with_nothing_selected_the_estate_states_its_governance_deficiencies() -> None:
    held = _estate()
    rows = dict((row[0], row[1]) for row in held.projection()["details"]["rows"])
    assert rows["Claims whose owner is not indexed"] == 1
    assert "gone" in rows["  contradicted: ghost"]
    assert rows["Applications whose repository is not indexed"] == 1
    assert rows["  app_z"] == "z"


def test_governance_changes_no_box_line_or_place() -> None:
    held = _estate()
    projected = held.projection()
    # The same boxes and lines as the structure alone states, whatever the claims.
    assert set(_boxes(projected)) == {"repository:a", "repository:b"}
    assert _pills(projected) == {"pill:dep:repository:a>repository:b": "3 call · 1 import"}
    assert projected["arrangement"] == "levels"


def test_details_state_a_containers_facts_and_a_dependencys_relationships() -> None:
    held = _estate()
    held.projection()
    held.click("repository:a")
    rows = dict((row[0], row[1]) for row in held.projection()["details"]["rows"])
    assert (rows["Relationships resolved"], rows["Relationships unresolved"]) == (4, 9)
    held.click("pill:dep:repository:a>repository:b")
    details = held.projection()["details"]["rows"]
    # Its evidence is exactly the relationships its count states.
    assert dict((row[0], row[1]) for row in details)["Relationships"] == 4


# -- An application's map (#1826) ------------------------------------------------------------

#: The application "a" and its declared input: a request its own code implements in
#: pkg/core.py, as code.f_object_map_flow_requests states it with its code_file_id and its
#: ancestor package_ids (code.f_object_map_package_ids, outermost first).
APPLICATION_READ = {
    "flows": [{"flow_key": "a", "label": "main", "entry_repository_key": "a", "entry_identity": "main",
               "entry_code_symbol_id": None}],
    "flow_commands": [],
    "flow_operations": [],
    "flow_requests": [{"application_name": "a", "application_request_id": "20:open",
                       "request_name": "open", "request_branch": "true", "description": "a.pkg.core.open_handler",
                       "code_symbol_id": 20, "node_key": "condition:1", "dotted_identity": "a.pkg.core.open_handler",
                       "repository_key": "a", "relative_path": "pkg/core.py", "coverage_status": "complete",
                       "coverage_reason": None, "source_line": 3, "code_file_id": 2,
                       "package_ids": ["package:a/pkg"]}],
}


class _ApplicationControl(_Control):
    """The structure reads with a third repository the application never reaches, and one
    symbol inside pkg/core.py; the flow steps of that symbol for the Flow reading; the four
    flow reads as for_application reads them."""

    def object_map_structure_children(self, containers: list[str], include_tests: bool) -> list[dict[str, Any]]:
        rows = super().object_map_structure_children(containers, include_tests)
        if "" in containers:
            rows.append(_row("", "repository:c", "repository", "c", 1, repository_key="c"))
        if "module:2" in containers:
            rows.append(_row("module:2", "symbol:20", "function", "open_handler", 0, path="pkg/core.py",
                             code_file_id=2, code_symbol_id=20))
        if "repository:b" in containers:
            rows.append(_row("repository:b", "package:b/lib", "package", "lib", 0, repository_key="b"))
        return rows

    def object_map_structure_links(self, nodes: list[str], include_tests: bool,
                                   evidence: dict[str, str] | None = None) -> list[dict[str, Any]]:
        # repository:b open: what repository:a reaches is its package lib.
        if "package:b/lib" in nodes and evidence is None:
            self.reads.append(("links", list(nodes)))
            return [{"source_node_id": "repository:a", "target_node_id": "package:b/lib",
                     "edge_kind": "call", "relationship_count": 3}]
        return super().object_map_structure_links(nodes, include_tests, evidence)

    def map_layout(self, *_: Any) -> None:
        """Its layout persistence (#1492): none saved."""
        return None

    def object_map_flow_steps(self, symbol_id: int) -> list[dict[str, Any]]:
        self.reads.append(("flow_steps", symbol_id))
        return [{"code_symbol_id": symbol_id, "node_key": None, "repository_key": "a",
                 "relative_path": "pkg/core.py"}]

    def object_map_flows(self) -> list[dict[str, Any]]:
        return [dict(row) for row in APPLICATION_READ["flows"]]

    def object_map_flow_commands(self) -> list[dict[str, Any]]:
        return [dict(row) for row in APPLICATION_READ["flow_commands"]]

    def object_map_flow_operations(self) -> list[dict[str, Any]]:
        return [dict(row) for row in APPLICATION_READ["flow_operations"]]

    def object_map_flow_requests(self) -> list[dict[str, Any]]:
        return [dict(row) for row in APPLICATION_READ["flow_requests"]]


def _application() -> tuple[ObjectMap, _ApplicationControl]:
    control = _ApplicationControl()
    return ObjectMap.for_application("a", control), control


def test_an_application_map_opens_collapsed_on_its_repository_and_what_it_depends_on() -> None:
    held, control = _application()
    projected = held.projection()
    # Its own repository and the repository it depends on, both collapsed -- the reader opens
    # what they want (the owner, 2026-12-01); no other repository.
    assert set(_boxes(projected)) == {"repository:a", "repository:b"}
    assert _boxes(projected)["repository:a"]["expanded"] is False
    assert _boxes(projected)["repository:b"]["expanded"] is False
    # Nothing opened: one structure read of the map's own level.
    assert [read for read in control.reads if read[0] == "children"] == [("children", [""])]
    # The map is the application's, not the estate.
    assert [step["label"] for step in projected["path"]] == ["a"]
    # Its readings are those its reads support: no empty Data Flow beside it.
    assert projected["readings"] == ["structure", "flow"]


def test_an_entry_point_is_titled_by_the_input_it_implements() -> None:
    held, _control = _application()
    held.projection()
    # The reader opens the repository, the package and the module holding the entry point.
    held.focus(opened=["repository:a", "package:a/pkg", "module:2"])
    boxes = _boxes(held.projection())
    assert boxes["symbol:20"]["title"] == "Request: open"
    # Its own name stays its label; any other box keeps its name as its title.
    assert boxes["symbol:20"]["label"] == "open_handler"
    assert boxes["module:2"]["title"] == "core.py"


def test_a_dependency_the_application_reaches_is_drawn_and_none_between_others() -> None:
    held, _control = _application()
    projected = held.projection()
    assert "repository:c" not in _boxes(projected)
    assert all("repository:c" not in pill for pill in _pills(projected))
    assert _pills(projected) == {"pill:dep:repository:a>repository:b": "3 call · 1 import"}
    # Opened, the dependency is drawn from the module that holds it.
    held.focus(opened=["repository:a", "package:a/pkg"])
    opened = held.projection()
    assert "repository:c" not in _boxes(opened)
    assert _pills(opened) == {"pill:dep:module:1>repository:b": "1 call · 1 import"}


def test_a_dependency_opened_is_drawn_in_its_own_box_holding_what_the_application_reaches() -> None:
    held, _control = _application()
    held.projection()
    held.focus(opened=["repository:b"])
    projected = held.projection()
    boxes = _boxes(projected)
    # The repository opened is drawn, open, and what the application reaches is inside it.
    assert boxes["repository:b"]["expanded"] is True
    assert boxes["package:b/lib"]["parent"] == "repository:b"
    assert _pills(projected) == {"pill:dep:repository:a>package:b/lib": "3 call"}


def test_an_entry_point_opens_its_operation_on_the_flow_reading() -> None:
    held, control = _application()
    held.projection()
    held.double_click("symbol:20")
    assert held.projection()["projection"] == "flow"
    assert ("flow_steps", 20) in control.reads


def test_a_selection_or_a_redraw_reads_nothing_and_a_structural_change_reads_again() -> None:
    control = _Control()
    held = ObjectMap({"kind": "inferred_architecture", "installation": "admin"},
                     STRUCTURE_PROJECTION, {name: [dict(r) for r in rows] for name, rows in READ.items()},
                     control=control)
    held.projection()
    first = list(control.reads)
    # Drawing again, and selecting a box: the screen's structure is the same -- nothing is read
    # but the selection's own details, once.
    held.projection()
    held.click("repository:a")
    held.projection()
    held.projection()
    after_selection = control.reads[len(first):]
    assert [read[0] for read in after_selection] == ["governance", "application", "capabilities"]
    # Opening a container changes the structure: it is read again.
    held.focus(opened=["repository:a"])
    held.projection()
    assert [read[0] for read in control.reads[len(first) + len(after_selection):]][:3] == [
        "children", "links", "governance"]


def test_the_estate_is_unchanged_by_the_application_scope() -> None:
    projected = _estate().projection()
    assert set(_boxes(projected)) == {"repository:a", "repository:b"}
    assert [step["label"] for step in projected["path"]] == ["Estate"]
