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


class _Control:
    """The two governed structure reads, answered from the fixture above."""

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


def test_a_repository_opens_in_place_and_its_dependencies_move_to_its_children() -> None:
    held = _estate()
    toggle = next(a for a in _boxes(held.projection())["repository:a"]["actions"] if a["kind"] == "toggle")
    held.click(toggle["id"])
    projected = held.projection()
    boxes = _boxes(projected)
    # Open, it is drawn in its own frame, its children inside the frame beside it; it stays
    # drawn, open, with its identity and its control.
    frames = {node["id"]: node for node in projected["nodes"] if node["kind"] == "frame"}
    assert set(frames) == {"frame:repository:a"} and "parent" not in frames["frame:repository:a"]
    assert {one: boxes[one]["parent"] for one in ("repository:a", "package:a/pkg", "module:1")} == {
        "repository:a": "frame:repository:a", "package:a/pkg": "frame:repository:a",
        "module:1": "frame:repository:a"}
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
    frames = {node["id"]: node.get("parent") for node in projected["nodes"] if node["kind"] == "frame"}
    # The package's frame inside the repository's; its module inside the package's frame.
    assert frames == {"frame:repository:a": None, "frame:package:a/pkg": "frame:repository:a"}
    assert _boxes(projected)["module:2"]["parent"] == "frame:package:a/pkg"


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
