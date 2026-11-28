"""The map object model's governing rule, enforced (#1701).

Rule every_map_entity_and_relationship_is_a_held_object (code.development_rule): every
meaningful map entity is a held map object extending its domain class, every relationship
a held MapRelationship, each with one canonical identity; ObjectMap owns registration and
resolution; published metadata never makes a second object; presentation renders the
model without interpreting raw domain facts; one shared mechanism owns selection; purely
presentational parts stay presentation. Each test detects a violation -- in the code, or
in what every map type draws -- rather than checking that approved classes exist.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Iterator

import pytest

import rey_lib.inferred_architecture as package
from rey_lib.inferred_architecture.map_objects import (
    BaseMapObject, MapColumn, MapDatabaseMember, MapParameter,
)
from rey_lib.inferred_architecture.map_presentation import RelationshipPill
from rey_lib.inferred_architecture.map_relationship import IndexReference, MapRelationship
from rey_lib.inferred_architecture.object_map import ObjectMap
from tests import test_object_map as maps
from tests import test_object_map_column_lineage as lineage

PACKAGE = Path(package.__file__).parent
#: The map objects the user ruled have no domain class to extend (#1700, #1703).
RULED_WITHOUT_DOMAIN = frozenset({"MapLocalVariable", "MapApplication"})
#: Presentation's own drawn parts (rule item 9): group headings.
PRESENTATIONAL_KINDS = frozenset({"group"})
#: The classes that own selection: generations for every reading, lineage reach for the
#: schema map and Column Zoom (rule item 8).
SELECTION_OWNERS = frozenset({"ReadingCommon", "SchemaReading"})
#: The marks a selection decides.
MARKS = frozenset({"focus", "first", "second", "upstream", "downstream", "subdued"})
#: The published row facts of the architecture relationships, which only their
#: relationship objects read (#1699).
RELATIONSHIP_ROW_FACTS = frozenset({
    "relationships", "area_links", "canonical_object_id", "linked_canonical_object_id",
    "is_direct", "relationship_count", "direct_relationship_count", "from_area_id",
    "to_area_id", "linked_object_key"})
#: The published row facts of the architecture areas and logical objects that no drawn
#: node carries under the same key (an area's statement is also its drawn node's hint).
ELEMENT_ROW_FACTS = frozenset({
    "claim_count", "internal_relationship_count", "crossing_relationship_count",
    "evaluation_outcome"})


def _subclasses(base: type) -> list[type]:
    """Every class derived from ``base``, at any depth."""
    found: list[type] = []
    for one in base.__subclasses__():
        found += [one, *_subclasses(one)]
    return found


def _tree(name: str) -> ast.Module:
    return ast.parse((PACKAGE / name).read_text(encoding="utf-8"))


def _owners(tree: ast.Module) -> Iterator[tuple[ast.AST, str, str]]:
    """Each node of a module with its enclosing class and function names."""
    def walk(node: ast.AST, owner: str, function: str) -> Iterator[tuple[ast.AST, str, str]]:
        for child in ast.iter_child_nodes(node):
            inner_owner = child.name if isinstance(child, ast.ClassDef) else owner
            inner_function = (child.name if isinstance(child, (ast.FunctionDef,
                                                               ast.AsyncFunctionDef))
                              else function)
            yield child, inner_owner, inner_function
            yield from walk(child, inner_owner, inner_function)
    yield from walk(tree, "", "")


# -- what every map type draws ------------------------------------------------------


def _drawn(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, ObjectMap, dict[str, Any]]]:
    """Every map type's screens, as the existing fixtures draw them: the schema map with a
    column selected, Column Zoom, the estate, an area, a logical object, Data Flow."""
    held, _ = lineage._map()
    held.focus(table="books", opened=["books", "trades", "db:3"], lineage="transforms")
    held.projection()
    held.click("db:22")
    yield "schema", held, held.projection()
    held.focus(column="db:22")
    yield "column zoom", held, held.projection()
    architecture = maps._architecture()
    yield "estate", architecture, architecture.projection()
    architecture.focus(level="area", area_id=10, hidden_relationships=[])
    yield "area", architecture, architecture.projection()
    architecture.focus(level="object", claim_id=1)
    yield "object", architecture, architecture.projection()
    flow = maps._data_flow_map(monkeypatch)
    yield "data flow", flow, maps._operation_screen(flow)


def _unheld_nodes(held: ObjectMap, projected: dict[str, Any]) -> list[str]:
    """The drawn nodes that are no held object, stand for none and are no presentational
    part; a relationship pill must draw a held IndexReference."""
    reading = held._reading
    wrong = []
    for node in projected["nodes"]:
        one = node["id"]
        if held.holds_object(one) or held.holds_object(reading.object_for(one)):
            continue
        if node["kind"] in PRESENTATIONAL_KINDS:
            continue
        if "relationship" in node and held.relationship(
                (IndexReference.KIND, node["relationship"])) is not None:
            continue
        wrong.append(one)
    return wrong


def _unheld_lines(held: ObjectMap, projected: dict[str, Any]) -> list[str]:
    """The drawn lines that are no held relationship's drawing: through the reading's
    line map, a held IndexReference, a pill's IndexReference, the scope's held
    relationship, or -- a drawn summary -- a held relationship joining its two ends."""
    reading = held._reading
    nodes = {node["id"]: node for node in projected["nodes"]}
    scope = {line["id"]: pair for line, pair in reading.scope()[1]}
    wrong = []
    for edge in projected["edges"]:
        one = edge["id"]
        pill = nodes.get(reading.pill_lines.get(one, ""), {})
        if (held.relationship(reading.lines.get(one, ())) is not None
                or held.relationship((IndexReference.KIND, one)) is not None
                or held.relationship((IndexReference.KIND, pill.get("relationship"))) is not None
                or (isinstance(scope.get(one), MapRelationship)
                    and held.relationship(scope[one].identity) is scope[one])):
            continue
        ends = tuple(held.object_named(end) if held.holds_object(end) else None
                     for end in (edge["source"], edge["target"]))
        if None not in ends and any(held.ends(relationship) == ends
                                    for relationship in held._relationships.values()):
            continue
        wrong.append(one)
    return wrong


def test_every_drawn_entity_is_a_held_map_object(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rule items 1, 4 and 9: every node of every map type is a held object, stands for
    one, or is a presentational part -- never a drawn entity the model does not hold."""
    for name, held, projected in _drawn(monkeypatch):
        assert _unheld_nodes(held, projected) == [], name


def test_every_drawn_line_is_a_held_relationship(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rule items 2 and 9: every line of every map type draws a held relationship -- or
    summarises held relationships joining its two ends."""
    for name, held, projected in _drawn(monkeypatch):
        assert _unheld_lines(held, projected) == [], name


def test_a_pill_is_its_index_reference_never_a_relationship_of_its_own(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Rule items 2 and 9: a relationship pill resolves to the IndexReference it draws;
    no relationship identity is the pill's or its halves'."""
    pills = 0
    for name, held, projected in _drawn(monkeypatch):
        drawn = {node["id"] for node in projected["nodes"] if "relationship" in node}
        for pill in drawn:
            pills += 1
            node = next(one for one in projected["nodes"] if one["id"] == pill)
            assert isinstance(held.relationship((IndexReference.KIND, node["relationship"])),
                              IndexReference), name
        named = {str(part) for identity in held._relationships for part in identity}
        halves = set(held._reading.pill_lines)
        assert not (drawn | halves) & named, name
    assert pills, "no map type drew a relationship pill to check"


def test_published_metadata_never_makes_a_second_object(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Rule items 4 and 6: each published member node is one held object -- a live member
    retaining it, or a MapDatabaseMember where none is live; never both."""
    for name, held, _ in _drawn(monkeypatch):
        nodes = [one.published.node for one in held._objects.values()
                 if isinstance(one, (MapColumn, MapParameter)) and one.published is not None]
        nodes += [one.node for one in held._objects.values()
                  if isinstance(one, MapDatabaseMember)]
        assert len(nodes) == len(set(nodes)), name
        assert all(held.object_named(node).map_identity == held._drawn[node] for node in nodes)


# -- the code -----------------------------------------------------------------------


def test_every_map_object_extends_its_domain_class() -> None:
    """Rule items 3 and 4: every map object class extends the domain class it declares,
    one per domain class, with one canonical identity; only a class the user ruled has
    no domain parent."""
    subjects: list[type] = []
    for one in _subclasses(BaseMapObject):
        subject = one.__dict__.get("SUBJECT")
        assert isinstance(getattr(one, "map_identity", None), property), one.__name__
        if one.__name__ in RULED_WITHOUT_DOMAIN:
            assert subject is None, one.__name__
            continue
        assert subject is not None and issubclass(one, subject), one.__name__
        assert not issubclass(subject, BaseMapObject), one.__name__
        subjects.append(subject)
    assert len(subjects) == len(set(subjects))


def test_every_relationship_states_its_identity_ends_and_details() -> None:
    """Rule items 2 and 4: every relationship class owns its identity, ends and details,
    under a kind of its own."""
    kinds = []
    for one in _subclasses(MapRelationship):
        for member in ("identity", "source", "target", "details"):
            assert member in one.__dict__, (one.__name__, member)
        kinds.append(one.__dict__["KIND"])
    assert len(kinds) == len(set(kinds))


@pytest.mark.parametrize("module", ["readings.py", "map_presentation.py"])
def test_only_the_object_map_touches_its_stores(module: str) -> None:
    """Rule item 5: readings and presentation use ObjectMap's published interface --
    registration and resolution are its own; no private member of the map is reached."""
    reached = sorted({f"{node.value.attr}.{node.attr}" for node, _, _ in _owners(_tree(module))
                      if isinstance(node, ast.Attribute) and node.attr.startswith("_")
                      and isinstance(node.value, ast.Attribute) and node.value.attr == "map"})
    assert reached == []


def _row_facts(module: str) -> set[str]:
    """The string keys a module reads by subscript or .get: the row facts it reads."""
    found: set[str] = set()
    for node, _, _ in _owners(_tree(module)):
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            found.add(str(node.slice.value))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get" and node.args
                and isinstance(node.args[0], ast.Constant)):
            found.add(str(node.args[0].value))
    return found


def test_presentation_never_interprets_a_relationships_published_row() -> None:
    """Rule item 7: the presentation draws relationships from their held objects, never
    from the published relationship rows."""
    assert _row_facts("map_presentation.py") & RELATIONSHIP_ROW_FACTS == set()


def test_presentation_never_constructs_or_holds_a_relationship() -> None:
    """Rule items 5 and 7 (#1716): a relationship is the reading's to construct and
    register through ObjectMap; the presentation draws the ones held -- it calls no
    hold_relationship and builds no relationship, by its class or a classmethod of it."""
    kinds = {one.__name__ for one in [MapRelationship, *_subclasses(MapRelationship)]}
    found = sorted(
        f"{function}:{node.lineno}"
        for node, _, function in _owners(_tree("map_presentation.py"))
        if isinstance(node, ast.Call) and (
            (isinstance(node.func, ast.Attribute) and node.func.attr == "hold_relationship")
            or (isinstance(node.func, ast.Name) and node.func.id in kinds)
            or (isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id in kinds)))
    assert found == []


def test_a_relationship_pill_is_its_own_presentation_object() -> None:
    """#1745 Slice B, rule item 9: a relationship pill is a presentation object, never held
    -- RelationshipPill owns its id, its half lines and what it is drawn as; MapPresentation
    composes pills and builds none of their parts itself: no node keyed by its relationship,
    no pill id spelled, no half-line map of its own."""
    found = sorted(
        f"{owner}.{function}:{node.lineno}"
        for node, owner, function in _owners(_tree("map_presentation.py"))
        if owner != "RelationshipPill" and (
            (isinstance(node, ast.Dict) and any(isinstance(key, ast.Constant)
                                                and key.value == "relationship"
                                                for key in node.keys))
            or (isinstance(node, ast.Constant) and node.value in ("pill:", ":to-pill", ":from-pill"))
            or (isinstance(node, ast.Attribute) and node.attr == "pill_lines"
                and isinstance(node.ctx, ast.Store))))
    assert found == []
    assert not issubclass(RelationshipPill, (BaseMapObject, MapRelationship))


def test_presentation_never_interprets_an_elements_published_row() -> None:
    """Rule item 7: an area's and a logical object's facts come from their held objects
    (#1702)."""
    assert _row_facts("map_presentation.py") & ELEMENT_ROW_FACTS == set()


def test_one_mechanism_owns_selection_marks() -> None:
    """Rule item 8: one function writes the drawn mark, the marks a selection decides are
    spelled only by the shared selection owners, and only they call that function -- a
    reading computing its own marks, or rendering them, is a violation, whatever any of
    the functions is called."""
    modules = ("readings.py", "map_presentation.py", "object_map.py")
    writers, deciders = set(), set()
    for module in modules:
        for node, owner, function in _owners(_tree(module)):
            if (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store)
                    and isinstance(node.slice, ast.Constant) and node.slice.value == "highlight"):
                writers.add(function)
            if (isinstance(node, ast.List) and node.elts
                    and all(isinstance(one, ast.Constant) and one.value in MARKS
                            for one in node.elts)):
                deciders.add(owner)
    assert len(writers) == 1
    # Whoever calls the one writer -- found by what it does, not by its name.
    renderers = {owner for module in modules for node, owner, _ in _owners(_tree(module))
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                 and node.func.attr in writers}
    assert deciders and deciders <= SELECTION_OWNERS
    assert renderers and renderers <= SELECTION_OWNERS


def test_the_flow_charts_entities_are_held_map_objects() -> None:
    """Rule item 1 for the Flow Charts reading: its overview's applications (#1703)."""
    held = maps._with_flows()
    held.focus(reading="flow")
    projected = held.projection()
    applications = [node for node in projected["nodes"] if node["kind"] == "flow"]
    assert applications and _unheld_nodes(held, {"nodes": applications}) == []
