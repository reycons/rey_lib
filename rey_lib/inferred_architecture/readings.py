"""The readings of one Map (#1490, #1482): how the map's subject is read.

ObjectMap owns the map -- its mapped objects and their state, the one authoritative
selection, its readings and which is active. Each Reading owns how that map is read:
its scope, its path, its projection, its focus and the navigation on its screen, and
its own screen state, kept while another reading is active. A Reading is not a
separate map: it refers to the ObjectMap that owns it and uses its objects, its
selection, its Control and its operations through that reference; it constructs no
map, duplicates no mapped object and holds no selection of its own.

    ReadingCommon   what every reading is and has: its screen state and contract
    ObjectReading   the estate's inferred architecture: areas and claims
    FlowReading     an application's input flows and their control flow
    SchemaReading   one database schema: overview, focused context, column lineage
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import replace
from typing import TYPE_CHECKING, Any, ClassVar, Final

from rey_lib.db.database_objects import (
    DatabaseChildIdentity, DatabaseObjectListing, DatabaseSchema,
)
from rey_lib.errors.error_utils import AppError, ConfigError, DatabaseError
from rey_lib.inferred_architecture.map_objects import (
    BaseMapObject, MapApplication, MapContainer, MapFile, MapLocalVariable,
)
from rey_lib.inferred_architecture.map_presentation import (
    _FLOW_AWAIT, _HIDDEN_LINES, MapPresentation,
)
from rey_lib.inferred_architecture.map_relationship import (
    AreaLink, ArchitectureRelationship, ArgumentPass, Derivation, ForeignKey,
    ForeignKeyColumn, IndexReference, StructureDependency,
)
from rey_lib.repository_map.indexed_database_object import IndexedDatabaseObject

if TYPE_CHECKING:
    # The map that owns a reading, named for type checking only (#1490): a reading
    # depends on the map it is handed, never on importing the map's module.
    from rey_lib.inferred_architecture.object_map import ObjectMap

#: One element or relation of the map's semantic scope, beside the source row it
#: maps (None where it maps none): the row is what a screen may draw from; the
#: element alone is the map's own identity.
_Mapped = tuple[dict[str, Any], "dict[str, Any] | None"]

_TABLE: Final = "table:"
_EXTERNAL: Final = "external:"
#: Column lineage levels on an opened table or view (#1426). Both draw the same
#: #1425 relationships: column flow hides the transforms between two columns,
#: derivation detail shows them with their expressions.
_COLUMN_FLOW: Final = "columns"
_DERIVATION_DETAIL: Final = "transforms"




_AREA: Final = "area:"
_CLAIM: Final = "claim:"
_FLOW: Final = "flow:"
_APPLICATION: Final = "application:"
_SYMBOL: Final = "symbol:"
#: The node type a claim is governed as -- the record ``record`` answers -- and the kind a
#: logical object's box states (#1650): the architecture's responsibility, never code.
CLAIM_NODE_TYPE: Final = "canonical_object"
_BOUNDARY: Final = "boundary:"
#: An operation's Data Flow screen (#1642), its rows and its lines.
_OPERATION: Final = "operation"
_INPUT: Final = "input:"
_ASSIGNED: Final = "assigned:"
_RETURNED: Final = "returned:"
_PASSES: Final = "passes:"
#: The published argument kind of an argument written as an expression (#1642).
_EXPRESSION: Final = "expression"
#: A flow screen with nothing to draw (#1438): an input's steps, an application's
#: inputs, or the applications themselves.
_NO_FLOW_STEPS: Final = "No flow steps are available for this input."
_NO_FLOW_INPUTS: Final = "No indexed inputs are available for this application."
_NO_FLOW_ENTRIES: Final = "No application entries are indexed."
#: A process route is read from the code, never from a run (#1438).
_STATIC_ROUTE: Final = "Static process route · no recorded run selected"
#: A partially covered flow (#1438), and why where its rows say.
_PARTIAL_COVERAGE: Final = "Partial coverage: {reason}"
_UNSUPPORTED_CONSTRUCTS: Final = "unsupported constructs"
#: The generations an object-focused map can hide (#1426 Map Options): the
#: objects one hop from the focused object, and those two hops away.
_GENERATIONS: Final = frozenset({1, 2})
#: The object types any database map can hide (#1426 Map Options).
_OBJECT_TYPES: Final = frozenset({"table", "view", "function", "procedure"})
_LINEAGE_LEVELS: Final = frozenset({_COLUMN_FLOW, _DERIVATION_DETAIL})
#: The focused lineage reads left to right, as the approved visual (#1426) shows.
_COLUMN_FOCUS_DIRECTION: Final = "RIGHT"
#: The focused lineage's key, in the theme's colours as the schema style draws them.
_COLUMN_FOCUS_LEGEND: Final = (
    {"label": "Table / View", "shape": "round-rectangle", "color": "var(--border)"},
    {"label": "Column", "shape": "round-rectangle", "color": "var(--ink)"},
    # A transform is a rounded pill on every map screen (#1466).
    {"label": "Transform", "shape": "round-rectangle", "color": "var(--progress-fill)"},
    {"label": "Column derivation (flow)", "shape": "line", "color": "var(--progress-fill)"},
)


class ReadingCommon(ABC):
    """What every reading of a map is and has (#1490).

    Its screen state is its own -- its focus screen, the path to it, the drawn ids
    its screen selects but never drills, what each drawn member row names, the line
    a relationship pill stands for, and the line its screen inspects -- and it keeps
    it while another reading is active. The mapped objects, their state and the
    selection are the map's.
    """

    #: The projection kind this reading is -- the reading abstraction declares each kind.
    KIND: ClassVar[str]
    #: The type of map this reading is, as its tab and its map's title name it (#1720).
    LABEL: ClassVar[str]
    #: The focus it opens on.
    OPENING: ClassVar[dict[str, Any]]
    #: The names of the map's reads this reading interprets (#1482 V4): it is handed
    #: those, by reference, and no other.
    READS: ClassVar[tuple[str, ...]] = ()
    #: What its screen says when it has nothing to draw (#1438).
    NOTHING_PUBLISHED: ClassVar[str] = ""

    def __init__(self, owner: ObjectMap, *, subject: dict[str, Any], control: Any,
                 read: dict[str, Any], database: DatabaseSchema | None,
                 index_installation: str, database_provider: str) -> None:
        """A reading of ``owner``, the map that constructs and holds it, with the fixed
        context the map was opened with -- references, never copies (#1482 C3 A)."""
        #: The map this reading reads, used only for its published capabilities: the
        #: selection, the objects' state and their retention, click / focus / projection.
        self.map = owner
        #: The subject the map is of.
        self.subject = subject
        #: The shared Control the map reads the index through.
        self.control = control
        #: The rows the map read for its subject -- the map's, read-only here: the
        #: object reading reads its claims, relationships, placements, areas and area
        #: links from it, the flow reading its flows and their bindings.
        self.read = read
        #: Its focus screen, its own; the map's focus is the active reading's screen with
        #: the objects' state lists the map holds (#1488 D).
        self.screen: dict[str, Any] = dict(self.OPENING)
        #: The traversed screens after its root, each with the focus it names.
        self.context_path: list[dict[str, Any]] = []
        #: The drawn ids its screen selects but never opens or drills (#1426).
        self.lineage_ids: set[str] = set()
        #: The column rows its screen last drew: a double-click focuses one.
        self.column_rows: set[str] = set()
        #: Each drawn lineage line to the relationship it is, and each drawn column flow
        #: to the members it runs through, as its last projection drew them (#1551).
        self.lines: dict[str, tuple[Any, ...]] = {}
        self.flows: dict[str, tuple[str, ...]] = {}
        #: Each half line of a relationship pill (#1477), to the pill it is.
        self.pill_lines: dict[str, str] = {}
        #: Each drawn part its last projection drew for an object -- a header row, a
        #: control, a group heading -- to that object, as presentation returned it.
        self.stands_for: dict[str, str] = {}
        #: Each drawn control to what pressing it changes: (object-state key, object).
        self.controls: dict[str, tuple[str, str]] = {}
        #: The line its screen inspects, with its indexed evidence; None for none.
        self.edge_inspection: dict[str, Any] | None = None

    @staticmethod
    def of(kind: str) -> type[ReadingCommon]:
        """The reading class of one projection kind.

        Raises:
            ConfigError: When no single reading is of that kind.
        """
        pending: list[type[ReadingCommon]] = list(ReadingCommon.__subclasses__())
        every: list[type[ReadingCommon]] = []
        while pending:
            one = pending.pop()
            every.append(one)
            pending.extend(one.__subclasses__())
        # A reading of a reading (#1642: Data Flow reads the architecture as the Object
        # reading does) is a reading of its own kind.
        readings = [one for one in every if one.__dict__.get("KIND") == kind]
        if len(readings) != 1:
            raise ConfigError(f"There is no reading of kind {kind!r}.")
        return readings[0]

    @abstractmethod
    def scope(self) -> tuple[list[_Mapped], list[_Mapped]]:
        """Its focused scope's elements and relations, each with the source row it maps."""

    @abstractmethod
    def path(self) -> list[dict[str, Any]]:
        """The path to its focused screen; each step names its focus."""

    @abstractmethod
    def project(self) -> dict[str, Any]:
        """Its focused screen, with what each element and relation draws."""

    @abstractmethod
    def focus(self, focus: dict[str, Any]) -> None:
        """Move its focus to the screen named.

        Raises:
            ConfigError: When the screen names nothing this map holds.
        """

    @abstractmethod
    def holds(self, node_id: str) -> bool:
        """Whether its scope holds the node."""

    @abstractmethod
    def drill(self, node_id: str) -> None:
        """Focus the node's own screen."""

    @abstractmethod
    def open(self, node_id: str) -> dict[str, Any] | None:
        """What a right-click on the node opens: its subject's identity envelope."""

    def notice(self, screen: dict[str, Any]) -> str:
        """What its screen says beside its drawing (#1438): why it is empty."""
        return "" if screen["nodes"] else self.NOTHING_PUBLISHED

    def double_click(self, node_id: str) -> None:
        """Drill into a node it holds; the drill clears the map's selection.

        Raises:
            ConfigError: When the node is none it holds.
        """
        if not self.holds(node_id):
            raise ConfigError(f"The map has no node {node_id!r}.")
        self.drill(node_id)
        self.map.click(None)

    def explain(self, node_id: str) -> dict[str, Any] | None:
        """The object an explain gesture names on its screen (#1925, #1836): the drawn
        object itself -- a box, an area, a group's object, a line, or the relationship a
        relationship pill stands for -- never its owner or what it opens.

        It becomes the map's selection, so the map's own read states it, and is named as
        the last projection drew it: its kind, its label and the identity its node
        carries; a line or pill as its relationship and its two ends. None when the
        node is none the screen draws.
        """
        # A half line through a pill is its pill's; a header row or control its object's.
        node_id = self.pill_lines.get(node_id, self.object_for(node_id))
        screen = self.map.projection()
        names = {node["id"]: node.get("label") or node["id"] for node in screen["nodes"]}
        node = next((one for one in screen["nodes"] if one["id"] == node_id), None)
        line = next((edge for edge in screen["edges"] if edge["id"] == node_id), None)
        if node is not None and node.get("relationship"):
            # A relationship pill is presentation (#1477): it explains the relationship
            # whose line it is drawn on, from the line's source to the line's target.
            into = next(edge for edge in screen["edges"] if edge["target"] == node_id)
            out_of = next(edge for edge in screen["edges"] if edge["source"] == node_id)
            line = {**into, "id": node["relationship"], "target": out_of["target"]}
        elif node is None and line is None:
            return None
        self.map.click(node_id)
        if line is not None:
            return {"member": node_id, "member_kind": "relationship",
                    "relationship": line.get("kind"),
                    "label": node.get("label") if node is not None else None,
                    "source": names.get(line["source"], line["source"]),
                    "target": names.get(line["target"], line["target"])}
        return {**dict(node.get("identity") or {}), "member": node_id,
                "member_kind": node.get("kind"), "label": names[node_id]}

    def selection_moved(self) -> None:
        """The map's selection moved: the line it inspected is no longer inspected."""
        self.edge_inspection = None

    def selected_member(self) -> dict[str, Any] | None:
        """The member row the map's selection is, on its screen; none here."""
        return None

    def object_for(self, node_id: str) -> str:
        """The object a drawn node stands for (#1545): a header row, its controls or a
        group heading its object, as the last projection drew it; any other node itself."""
        return self.stands_for.get(node_id, node_id)

    #: What pressing each kind of drawn control changes (#1552): the object-state list
    #: of the object it is on -- its rows shown, its column lines or its header lines
    #: hidden, its neighbours shown.
    CONTROL_STATES: ClassVar[dict[str, str]] = {
        "toggle": "opened", "links": "hidden_connections",
        "relations": "hidden_relationships", "neighbours": "shown_neighbours"}

    def control_for(self, node_id: str) -> tuple[str, str] | None:
        """What pressing a drawn control changes -- (object-state key, object) -- for the
        control the last projection drew there; None for no control."""
        drawn = self.controls.get(node_id)
        return (self.CONTROL_STATES[drawn[0]], drawn[1]) if drawn is not None else None

    def opened_name(self, element_id: str) -> str:
        """The name an element is listed by in the opened list: its own id here."""
        return element_id

    def _is_code(self, node: dict[str, Any]) -> bool:
        """Whether a drawn node stands for a code object (#1461): its held mapped
        object's own answer (IS_CODE_OBJECT); a node naming no held object is none."""
        return (self.map.holds_object(node["id"])
                and self.map.object_named(node["id"]).IS_CODE_OBJECT)

    def _hold_context(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                      also: dict[str, tuple[str, ...]]) -> None:
        """Hold what a context read identifies (code.f_object_map_table_context, #1360) --
        the one construction every reading uses (#1633): each node its mapped object (named
        also by ``also``), each listed member its own (#1561), each line its relationship
        (#1491); a database object labelled by its indexed name, a code object by its
        dotted identity as the read states it."""
        for node in nodes:
            # Every drawn object is a mapped object (#1488), built from the published symbol
            # the read states for it (#1840); that is the object's, not what is drawn.
            self.map.hold_node(node, *also.get(node["id"], ()))
            node.pop("index_object", None)
            # Each method the read lists is its own mapped object (#1561), owned by the
            # class whose row it is.
            for member in node.get("members") or []:
                self.map.hold_method(member, int(node["identity"]["code_symbol_id"]))
            # A code object (#1461) is drawn as itself, labelled by its dotted identity as
            # the read states it; a database object by its indexed name.
            if not self._is_code(node) and (node.get("identity") or {}).get("object_type"):
                schema, name, _ = self.map.object_named(node["id"]).lineage_identity
                node["label"] = f"{schema}.{name}"
        # Every relationship the read states is the map's, by the read's own ids (#1491).
        for edge in edges:
            self.map.hold_relationship(IndexReference.read(edge))

    def _retain(self, presentation: MapPresentation) -> None:
        """Keep what its presentation drew for the gestures that follow (#1545)."""
        self.lineage_ids |= presentation.drawn_ids
        self.pill_lines = dict(presentation.pill_lines)
        self.stands_for = dict(presentation.stands_for)
        self.controls = dict(presentation.controls)
        self.column_rows = set(presentation.column_rows)
        self.lines = dict(presentation.lines)
        self.flows = dict(presentation.flows)

    def highlights(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                   graph: dict[str, Any],
                   ) -> tuple[str | None, dict[str, list[str]], dict[str, list[str]]]:
        """What the map's selection highlights on this screen (#1099): the selection
        shown, and each node's and edge's marks -- ``focus`` the selected node,
        ``first`` it and what it links to directly (and the links among those),
        ``second`` what those link to next; none when nothing here is selected. ``graph``
        is what presentation drew (MapPresentation.graph)."""
        selected = self.map.selection_in({node["id"] for node in nodes}
                                         | {edge["id"] for edge in edges})
        chosen_edge = next((edge for edge in edges if edge["id"] == selected), None)
        if chosen_edge is not None:
            endpoints = {chosen_edge["source"], chosen_edge["target"]}
            return (selected, {node["id"]: ["first"] for node in nodes if node["id"] in endpoints},
                    {str(selected): ["focus", "first"]})
        # An object panel's genealogy is between objects (#1426): a line ending at one
        # of a panel's rows ends at that panel, however far it is expanded -- but at a
        # selected row (a Python member, #1464), which is the selection's own.
        owner = {row: panel for row, panel in graph["holders"].items() if row != selected}

        def ends_of(edge: dict[str, Any]) -> set[str]:
            return {owner.get(edge["source"], edge["source"]),
                    owner.get(edge["target"], edge["target"])}

        near: dict[str, set[str]] = {}
        for edge in edges:
            source, target = (owner.get(edge["source"], edge["source"]),
                              owner.get(edge["target"], edge["target"]))
            near.setdefault(source, set()).add(target)
            near.setdefault(target, set()).add(source)
        # A transform is between the objects it joins, never a generation of its own:
        # the objects beyond it are as near as it is, and it is marked with them.
        between = graph["between"]

        def reached(start: str) -> tuple[set[str], set[str]]:
            found: set[str] = set()
            passed: set[str] = set()
            pending = list(near.get(start, set()))
            while pending:
                one = pending.pop()
                if one == start or one in found or one in passed:
                    continue
                if one in between:
                    passed.add(one)
                    pending.extend(near.get(one, set()))
                else:
                    found.add(one)
            return found, passed

        first: set[str] = set()
        second: set[str] = set()
        if selected:
            objects, passed = reached(selected)
            first = objects | passed
            for one in objects:
                further, through = reached(one)
                second |= further | through
            second -= first | {selected}
        node_marks = {node["id"]: (["focus", "first"] if node["id"] == selected else
                                   ["first"] if node["id"] in first else
                                   ["second"] if node["id"] in second else [])
                      for node in nodes}
        edge_marks = {}
        for edge in edges:
            ends = ends_of(edge)
            edge_marks[edge["id"]] = (["first"] if selected in ends or ends <= first else
                                      ["second"] if ends & first and ends & second else [])
        return selected, node_marks, edge_marks

    def _highlighted(self, presentation: MapPresentation, nodes: list[dict[str, Any]],
                     edges: list[dict[str, Any]]) -> str | None:
        """Decide this screen's highlighting and have presentation draw it; the
        selection shown."""
        selected, node_marks, edge_marks = self.highlights(nodes, edges,
                                                           presentation.graph(nodes))
        presentation.render_marks(nodes, edges, node_marks, edge_marks)
        return selected

    def _selects_only(self, node_id: str) -> bool:
        """Whether the node is one its screen selects and never opens or drills: a
        column, transform or derivation, or one of its scope's lines."""
        return node_id in self.lineage_ids or any(
            edge["id"] == node_id for edge, _ in self.scope()[1])


class ObjectReading(ReadingCommon):
    """The estate's inferred architecture: the estate, its areas and their claims."""

    KIND: ClassVar[str] = "object"
    LABEL: ClassVar[str] = "Object Map"
    READS: ClassVar[tuple[str, ...]] = ("claims", "relationships", "placements", "areas",
                                        "area_links")
    NOTHING_PUBLISHED: ClassVar[str] = "No inferred-architecture areas are published."
    OPENING: ClassVar[dict[str, Any]] = {"level": "estate"}
    # The shown area's context read (#1633), kept while its screen is shown.
    _context_area: int | None = None
    _context: dict[str, Any] | None = None

    def scope(self) -> tuple[list[_Mapped], list[_Mapped]]:
        """The estate, the focused area or the focused claim, with their relations."""
        level = self.screen.get("level")
        if level == "area":
            return self._area_scope(self.screen["area_id"])
        if level == "object":
            return self._object_scope(self.screen["claim_id"])
        return self._estate_scope()

    def path(self) -> list[dict[str, Any]]:
        """Estate first, then the traversed area and claim."""
        return [{"value": "estate", "label": "Estate", "focus": {"level": "estate"}},
                *self.context_path]

    def focus(self, focus: dict[str, Any]) -> None:
        """The estate, an area or a claim, as the path names it.

        Raises:
            ConfigError: When the screen names nothing this map holds.
        """
        level = str(focus.get("level") or "")
        before = dict(self.screen)
        if level == "estate":
            self.screen = {"level": "estate"}
        elif level == "area" and self._area(focus.get("area_id")) is not None:
            self.screen = {"level": "area", "area_id": int(focus["area_id"])}
        elif level == "object" and self._claim(focus.get("claim_id")) is not None:
            area_id = focus.get("area_id")
            self.screen = {"level": "object", "claim_id": int(focus["claim_id"]),
                               "area_id": int(area_id) if area_id is not None else None}
        else:
            raise ConfigError(f"The map has no screen {focus!r}.")
        if level == "estate":
            self.context_path = []
        elif level == "area":
            area = self._area(self.screen["area_id"]) or {}
            self.context_path = [{"value": f"area:{self.screen['area_id']}",
                                  "label": area.get("area_label", ""),
                                  "focus": dict(self.screen)}]
        else:
            area_id = self.screen.get("area_id")
            area_value = f"area:{area_id}"
            if area_id is not None and not any(s["value"] == area_value for s in self.context_path):
                area = self._area(area_id) or {}
                self.context_path = [{"value": area_value, "label": area.get("area_label", ""),
                                      "focus": {"level": "area", "area_id": area_id}}]
            elif area_id is None and any(s["focus"].get("level") == "area"
                                         for s in self.context_path):
                self.context_path = []
            claim = self._claim(self.screen["claim_id"]) or {}
            value = f"object:{self.screen['claim_id']}"
            at = next((i for i, s in enumerate(self.context_path) if s["value"] == value),
                      len(self.context_path))
            self.context_path = self.context_path[:at] + [{
                "value": value, "label": claim.get("owner_qualified_name") or claim.get("object_key", ""),
                "focus": dict(self.screen)}]
        self.edge_inspection = None
        # Whose relationship lines are hidden (#1633): the focus's list, as a database
        # map's (the whole view's lines on / off and each panel's control). An area's
        # screen, entered, starts with its lines to other areas off -- its own objects'
        # relationships shown -- for the existing controls to reveal.
        hidden = [str(one) for one in focus.get("hidden_relationships") or []]
        if "hidden_relationships" not in focus and level == "area" and self.screen != before:
            hidden = [element["id"] for element, _ in self._area_scope(self.screen["area_id"])[0]
                      if element.get("role") in ("elsewhere", "outside")]
        # Every other object state the focus names, as a database map holds them (#1633):
        # which classes are open, whose member lines are hidden, whose neighbours shown.
        lists = {key: [str(one) for one in focus.get(key) or []]
                 for key in ("opened", "hidden_connections", "shown_neighbours")}
        self.map.hold_lists({**{key: value for key, value in lists.items() if value},
                             **({"hidden_relationships": hidden} if hidden else {})})

    def open(self, node_id: str) -> dict[str, Any] | None:
        """A relationship opens its one indexed source file; a claim its owner's File;
        an area nothing.

        Raises:
            AppError: When a relationship has no, or more than one, indexed source file.
            ConfigError: When the node is none it holds, or the claim names no owner file.
        """
        edge = self._mapped_edge(node_id)
        if edge is not None:
            rows = (self.edge_inspection["evidence"] if self.edge_inspection is not None
                    and self.edge_inspection["id"] == node_id
                    else self._read_edge_evidence(edge[1]))
            files = {(r["repository_key"], r["relative_path"]) for r in rows
                     if r.get("repository_key") and r.get("relative_path")}
            if not files:
                raise AppError("This relationship has no indexed source file to open.")
            if len(files) != 1:
                raise AppError(f"This relationship has {len(files)} source files; "
                               "inspect its indexed evidence.")
            repository, path = next(iter(files))
            return self.map.hold_file(MapFile(f"{repository}/{path}")).opening()
        if not self.holds(node_id):
            raise ConfigError(f"The map has no node {node_id!r}.")
        claim = self._claim_keyed(node_id)
        if claim is None:
            return None
        relative_path = str(claim.get("owner_subject_id") or "")
        if not relative_path:
            raise ConfigError("This claim names no owner file to open.")
        return self.map.hold_file(MapFile(relative_path)).opening()

    def double_click(self, node_id: str) -> dict[str, Any] | None:
        """A relationship is selected and inspected with its indexed evidence; a logical
        object with a published physical owner opens that owner's physical Object Map by
        its identity (#1638); any other node it holds -- an area, an object with no
        published owner -- is drilled into."""
        edge = self._mapped_edge(node_id)
        if edge is None:
            if self._claim_keyed(node_id) is not None and self.holds(node_id):
                owner = self.map.object_named(node_id).owner_code_symbol_id
                if owner is not None:
                    return {"identity": {"kind": "database_schema", "code_symbol_id": owner}}
            # A class panel's member row (#1633): its class's physical Object Map.
            member = next((one for node in (self._context or {}).get("nodes") or []
                           for one in node.get("members") or [] if one["id"] == node_id), None)
            if member is not None and member.get("owner_code_symbol_id") is not None:
                return {"identity": {"kind": "database_schema",
                                     "code_symbol_id": int(member["owner_code_symbol_id"])}}
            super().double_click(node_id)
            return None
        evidence = self._read_edge_evidence(edge[1])
        self.map.click(node_id)
        self.edge_inspection = {"id": node_id, "evidence": evidence}

    def _mapped_edge(self, edge_id: str) -> _Mapped | None:
        """A visible code-map relationship of this reading's scope and its existing
        index row (#1491)."""
        return next((pair for pair in self.scope()[1] if pair[0]["id"] == edge_id), None)

    def _read_edge_evidence(self, relationship: Any) -> list[dict[str, Any]]:
        """Read supporting call sites through the existing canonical-region view --
        evidence for this reading's lines, from its held relationship (#1699): a
        relationship's own objects, an area link's areas' placements (#1482 C3)."""
        if relationship is None or self.control is None:
            raise AppError("This map has no configured index connection for relationship evidence.")
        if isinstance(relationship, ArchitectureRelationship):
            sources = [relationship.object_id]
            targets = [relationship.linked_object_id]
        else:
            sources = sorted({p["canonical_object_id"] for p in self.read.get("placements", [])
                              if p["inferred_architecture_area_id"] == relationship.from_area_id})
            targets = sorted({p["canonical_object_id"] for p in self.read.get("placements", [])
                              if p["inferred_architecture_area_id"] == relationship.to_area_id})
        if not sources or not targets:
            return []
        return [dict(r) for r in self.control.object_map_edge_evidence(sources, targets)]

    def _claim(self, claim_id: Any) -> dict[str, Any] | None:
        if claim_id is None:
            return None
        return next((c for c in self.read.get("claims", [])
                     if c.get("canonical_object_id") == int(claim_id)), None)

    def _claim_keyed(self, key: str) -> dict[str, Any] | None:
        """The claim of this map's inventory a ``claim:<id>`` key names, or None."""
        ident = key[len(_CLAIM):] if key.startswith(_CLAIM) else ""
        return self._claim(ident) if ident.isdigit() else None

    def holds(self, node_id: str) -> bool:
        """Whether this map's inventory holds the area or claim a node names."""
        if node_id.startswith(_AREA):
            ident = node_id[len(_AREA):]
            return ident.isdigit() and self._area(ident) is not None
        return self._claim_keyed(node_id) is not None

    def _area(self, area_id: Any) -> dict[str, Any] | None:
        if area_id is None:
            return None
        return next((a for a in self.read.get("areas", [])
                     if a.get("inferred_architecture_area_id") == int(area_id)), None)

    def drill(self, node_id: str) -> None:
        if node_id.startswith(_AREA):
            self.map.focus(level="area", area_id=int(node_id[len(_AREA):]))
            return
        # Into the claim; the object screen remembers the area it was reached
        # from. Drilling into the focused claim keeps it in focus.
        self.map.focus(level="object", claim_id=int(node_id[len(_CLAIM):]),
                       area_id=self.screen.get("area_id"))

    def project(self) -> dict[str, Any]:
        """The focused screen: the scope, with what each element and relation draws."""
        elements, relations = self.scope()
        level = self.screen.get("level")
        presentation = MapPresentation(self.map, self.map.current_focus)
        nodes, edges = presentation.architecture(level, elements, relations)
        # Each area and logical object a panel in the database map's language, its lines
        # hidden where its relationships are, and the whole view's lines on / off (#1633).
        unrelated = self.map.flagged("hidden_relationships")
        panels = [dict(node) for node in nodes if node["kind"] in ("area", "claim")]
        presentation.drop_hidden_lines(nodes, edges, set(), unrelated)
        hints, summaries, evaluations = self._panel_facts(nodes, level)
        classes: set[str] = set()
        # An estate area that holds objects opens in place through its +/- (#1654): its
        # opened state, as the map holds it, shows its objects as its rows.
        openable: set[str] = set()
        opened: set[str] = set()
        if level == "estate":
            openable = {node["id"] for node in nodes if node["kind"] == "area"
                        and self.map.holds_object(node["id"])
                        and self.map.object_named(node["id"]).opens}
            opened = self.map.flagged("opened") & openable
            presentation.area_rows(nodes, {area: self._area_held(area) for area in sorted(opened)})
        elif level == "area":
            presentation.boundary_rows(nodes, edges, self._boundary_ends(relations))
            classes = self._class_panels(presentation, nodes, edges, hints)
        # A logical object's controls are the view's pill's (the user, 2026-11-24): only an
        # area's box supports its own relationship action (#1646).
        presentation.architecture_panels(
            nodes, unrelated, hints, summaries, evaluations,
            controlled={node["id"] for node in nodes if node["kind"] == "area"},
            openable=openable, opened=opened)
        # A logical object's box is a logical object, never its class (#1650): it states its
        # governed kind, whether drawn as its class's box or alone.
        for node in nodes:
            if node["kind"] == "claim" and not node.get("parent") and "title" in node:
                node["object_type"] = CLAIM_NODE_TYPE
        self._retain(presentation)
        details = self._details(presentation)
        openable = [node for node in panels if node["id"] in classes]
        return {"nodes": nodes, "edges": edges, "path": self.path(), "details": details,
                "legend": presentation.object_legend(),
                **presentation.view_actions(
                    openable, [node for node in panels if node["id"] not in classes], False,
                    {node["id"]: node["id"] for node in openable}, kinds=(),
                    lines=_HIDDEN_LINES if classes else tuple(
                        one for one in _HIDDEN_LINES if one[1] == "hidden_relationships")),
                "selected": self._highlighted(presentation, nodes, edges)}

    def _class_panels(self, presentation: MapPresentation, nodes: list[dict[str, Any]],
                      edges: list[dict[str, Any]], hints: dict[str, str]) -> set[str]:
        """An area's logical objects as the database Object Map draws a Python class
        (#1633): each object whose published owner the context read identifies is that
        class's panel -- its members, its +/-, its member-line, relationship and neighbour
        controls -- and the read's resolved calls between them are the member lines, the
        published relationships the header lines. One set read for the area's owners,
        held by the one construction every reading uses. Answers the class panels."""
        context = self._area_context()
        if not context:
            return set()
        owner_of = {node["id"]: f"{_SYMBOL}{self.map.object_named(node['id']).owner_code_symbol_id}"
                    for node in nodes if node["kind"] == "claim" and not node.get("parent")
                    and node.get("role") == "" and self.map.holds_object(node["id"])
                    and self.map.object_named(node["id"]).owner_code_symbol_id is not None}
        read = {node["id"]: node for node in context["nodes"]}
        claims_of: dict[str, list[str]] = {}
        for claim, owner in owner_of.items():
            if owner in read:
                claims_of.setdefault(owner, []).append(claim)
        classes = {claim for claims in claims_of.values() for claim in claims}
        for node in nodes:
            if node["id"] in classes:
                held = read[owner_of[node["id"]]]
                node["members"] = list(held.get("members") or [])
                node["identity"] = dict(held.get("identity") or {})
        # The member lines: each resolved call between two of the area's classes, from
        # the member it leaves to the member it reaches.
        for edge in context["edges"]:
            if not (edge.get("from_member") or edge.get("to_member")):
                continue
            for source in claims_of.get(edge["source"], []):
                for target in claims_of.get(edge["target"], []):
                    edges.append({**edge, "id": f"{edge['id']}:{source}:{target}",
                                  "source": source, "target": target})
        opened = self.map.flagged("opened") & classes
        # A class box supports no actions of its own, nor do its member rows: the view's
        # pill holds them (the user, 2026-11-24, #1646).
        presentation.er_headers(nodes, [node for node in nodes if node["id"] in classes],
                                opened, [], {}, classes,
                                {kind: self.map.flagged(state)
                                 for kind, state in self.CONTROL_STATES.items()},
                                controlled=set())
        for node in nodes:
            if node["id"] in classes and hints.get(node["id"]):
                node["hint"] = hints[node["id"]]
        presentation.member_rows(nodes, edges, opened, classes,
                                 self.map.flagged("shown_neighbours"), set())
        presentation.drop_hidden_lines(nodes, edges, self.map.flagged("hidden_connections"), set())
        # Repeated lines between two boxes, one of them collapsed, one line (#1719); a row
        # drawn only for a line it took goes (#1560).
        presentation.consolidate_lines(nodes, edges, opened)
        presentation.drop_unconnected_members(nodes, edges)
        return classes

    def _area_context(self) -> dict[str, Any] | None:
        """The area's classes as one context read (#1633): its objects' published owners as
        a set of roots -- their members and the lines between them -- held by the one
        construction; read once per area, kept while its screen is shown."""
        area_id = self.screen.get("area_id")
        if self.control is None or area_id is None:
            return None
        if self._context_area == area_id:
            return self._context
        owners = sorted({f"{_SYMBOL}{held.owner_code_symbol_id}"
                         for held in (self.map.object_named(f"{_CLAIM}{one}")
                                      for one in self._area_members(int(area_id))
                                      if self.map.holds_object(f"{_CLAIM}{one}"))
                         if held.owner_code_symbol_id is not None})
        context: dict[str, Any] | None = None
        if owners:
            rows = list(self.control.object_map_table_context(
                None, "", None, None, None, None, "table", "", nodes=owners))
            if rows:
                nodes = [dict(node) for node in rows[0].get("nodes") or []]
                edges = [dict(edge) for edge in rows[0].get("edges") or []]
                self._hold_context(nodes, edges, {})
                context = {"nodes": nodes, "edges": edges}
        self._context_area, self._context = area_id, context
        return context

    def _panel_facts(self, nodes: list[dict[str, Any]], level: Any,
                     ) -> tuple[dict[str, str], dict[str, str], dict[str, dict[str, int]]]:
        """What each drawn panel's held object states (#1633): its rollover -- an area's
        purpose statement, an object's responsibility -- and, for an area on the estate,
        how many objects it holds and their evaluations, counted."""
        hints: dict[str, str] = {}
        summaries: dict[str, str] = {}
        evaluations: dict[str, dict[str, int]] = {}
        for node in nodes:
            if node.get("parent") or node["kind"] not in ("area", "claim") \
                    or not self.map.holds_object(node["id"]):
                continue
            held = self.map.object_named(node["id"])
            if node["kind"] == "claim":
                hints[node["id"]] = held.responsibility
                continue
            hints[node["id"]] = held.statement
            if level != "estate":
                continue
            count = len(held.members)
            summaries[node["id"]] = ("No mapped objects" if not count else
                                     f"{count} object" if count == 1 else f"{count} objects")
            outcomes: dict[str, int] = {}
            for member in held.members:
                if self.map.holds_object(f"{_CLAIM}{member}"):
                    outcome = self.map.object_named(f"{_CLAIM}{member}").evaluation_outcome
                    outcomes[outcome] = outcomes.get(outcome, 0) + 1
            if outcomes:
                evaluations[node["id"]] = outcomes
        return hints, summaries, evaluations

    def _boundary_ends(self, relations: list[_Mapped]) -> dict[str, tuple[str, str, str, str]]:
        """For each line of an area's screen that reaches another area (#1633): that area's
        node, and the object there its held relationship links (#1699) -- its id, label
        and evaluation, as the held object states them."""
        inside = set(self._area_members(self.screen["area_id"]))
        ends: dict[str, tuple[str, str, str, str]] = {}
        for relation, relationship in relations:
            for end in (relation["source"], relation["target"]):
                if not end.startswith(_AREA):
                    continue
                other = (relationship.linked_object_id if relationship.object_id in inside
                         else relationship.object_id)
                name = f"{_CLAIM}{other}"
                if self.map.holds_object(name):
                    held = self.map.object_named(name)
                    ends[relation["id"]] = (end, name, held.label, held.evaluation_outcome)
        return ends

    def _area_held(self, area: str) -> list[tuple[str, str, str]]:
        """What an opened estate area shows in place (#1654): each object placed in it,
        in its held object's order -- its id, label and evaluation, as the held object
        states them; an object the map does not hold is not drawn."""
        names = (f"{_CLAIM}{member}" for member in self.map.object_named(area).members)
        return [(name, self.map.object_named(name).label,
                 self.map.object_named(name).evaluation_outcome)
                for name in names if self.map.holds_object(name)]

    def _area_members(self, area_id: int) -> tuple[int, ...]:
        """The objects placed in an area, as its held object states them."""
        return tuple(self.map.object_named(f"{_AREA}{area_id}").members)

    def _estate_scope(self) -> tuple[list[_Mapped], list[_Mapped]]:
        """Every area, in its published order (#1633), beside its held object (#1702), and
        every area-to-area link beside its held AreaLink (#1699). An area's objects are on its
        own screen."""
        areas = sorted((self.map.object_named(f"{_AREA}{row['inferred_architecture_area_id']}")
                        for row in self.read.get("areas", [])),
                       key=lambda area: (area.sort_order, area.area_id))
        # Each area beside its held object (#1702), never its read row.
        elements: list[_Mapped] = [({
            "id": f"{_AREA}{area.area_id}", "kind": "area", "area_id": area.area_id,
            "label": area.label, "role": "" if area.members else "empty",
        }, area) for area in areas]
        links = [self.map.hold_relationship(AreaLink.read(row))
                 for row in self.read.get("area_links", [])]
        relations: list[_Mapped] = [({
            "id": f"link:{link.from_area_id}:{link.to_area_id}", "kind": "link",
            "source": f"{_AREA}{link.from_area_id}", "target": f"{_AREA}{link.to_area_id}",
        }, link) for link in links]
        return elements, relations

    def _claim_element(self, claim: dict[str, Any], role: str = "") -> _Mapped:
        """One logical object drawn, beside its held object (#1702), never its read row."""
        return ({
            "id": f"{_CLAIM}{claim['canonical_object_id']}", "kind": "claim",
            "claim_id": claim["canonical_object_id"],
            "label": claim.get("owner_qualified_name") or claim.get("object_key"),
            "role": role,
        }, self.map.object_named(f"{_CLAIM}{claim['canonical_object_id']}"))

    @staticmethod
    def _relationship(relationship: ArchitectureRelationship, relation_id: str, source: str,
                      target: str) -> _Mapped:
        """One drawn line of a held relationship (#1699), beside it."""
        return ({"id": relation_id, "kind": "relationship", "source": source,
                 "target": target}, relationship)

    def _relationships(self) -> list[ArchitectureRelationship]:
        """The published relationships between logical objects, each held by the map as
        its one relationship object (#1699); the read's rows only construct them."""
        return [self.map.hold_relationship(ArchitectureRelationship.read(row))
                for row in self.read.get("relationships", [])]

    def _area_scope(self, area_id: int) -> tuple[list[_Mapped], list[_Mapped]]:
        """One area's claims and their links.

        A link with both claims in the area joins them. A link leaving the area
        is drawn to each area the other claim is placed in, as that area's node;
        a claim placed nowhere is drawn as itself.
        """
        claims = {c["canonical_object_id"]: c for c in self.read.get("claims", [])}
        areas_of: dict[int, set[int]] = {}
        for placement in self.read.get("placements", []):
            areas_of.setdefault(placement["canonical_object_id"], set()).add(
                placement["inferred_architecture_area_id"])
        labels = {a["inferred_architecture_area_id"]: a["area_label"]
                  for a in self.read.get("areas", [])}
        inside = {claim_id for claim_id, areas in areas_of.items() if area_id in areas}

        elements: dict[str, _Mapped] = {}
        for claim_id in sorted(inside):
            if claim_id in claims:
                elements[f"{_CLAIM}{claim_id}"] = self._claim_element(claims[claim_id])

        def outside(claim_id: int) -> list[str]:
            elsewhere = sorted(areas_of.get(claim_id, set()))
            if not elsewhere:
                if claim_id in claims:
                    elements[f"{_CLAIM}{claim_id}"] = self._claim_element(
                        claims[claim_id], "outside")
                return [f"{_CLAIM}{claim_id}"]
            for other in elsewhere:
                elements[f"{_AREA}{other}"] = ({"id": f"{_AREA}{other}", "kind": "area",
                                                "area_id": other, "label": labels.get(other, ""),
                                                "role": "elsewhere"}, None)
            return [f"{_AREA}{other}" for other in elsewhere]

        relations: list[_Mapped] = []
        for relationship in self._relationships():
            source_id, target_id = relationship.object_id, relationship.linked_object_id
            relation_id = f"relationship:{source_id}:{target_id}"
            if source_id in inside and target_id in inside:
                relations.append(self._relationship(
                    relationship, relation_id, f"{_CLAIM}{source_id}", f"{_CLAIM}{target_id}"))
            elif source_id in inside:
                for target in outside(target_id):
                    relations.append(self._relationship(
                        relationship, f"{relation_id}:{target}", f"{_CLAIM}{source_id}",
                        target))
            elif target_id in inside:
                for source in outside(source_id):
                    relations.append(self._relationship(
                        relationship, f"{relation_id}:{source}", source,
                        f"{_CLAIM}{target_id}"))
        return list(elements.values()), relations

    def _object_scope(self, claim_id: int) -> tuple[list[_Mapped], list[_Mapped]]:
        """One claim and the claims it is directly linked with, in both directions."""
        claims = {c["canonical_object_id"]: c for c in self.read.get("claims", [])}
        elements: dict[str, _Mapped] = {}
        if claim_id in claims:
            elements[f"{_CLAIM}{claim_id}"] = self._claim_element(claims[claim_id], "focus")
        relations: list[_Mapped] = []
        for relationship in self._relationships():
            ends = (relationship.object_id, relationship.linked_object_id)
            if claim_id not in ends:
                continue
            for end in ends:
                if end != claim_id and end in claims:
                    elements[f"{_CLAIM}{end}"] = self._claim_element(claims[end])
            relations.append(self._relationship(
                relationship, f"relationship:{ends[0]}:{ends[1]}", f"{_CLAIM}{ends[0]}",
                f"{_CLAIM}{ends[1]}"))
        return list(elements.values()), relations

    def _details(self, presentation: MapPresentation) -> dict[str, Any] | None:
        """What is selected, as presentation draws it: a relationship's kind and ends --
        its row's own object keys, else the drawn names -- and, once inspected, its
        indexed evidence; else the focused claim's own row."""
        edge = self._mapped_edge(self.map.selected or "")
        if edge is not None:
            element, relationship = edge
            names = {n["id"]: n.get("label", n["id"]) for n, _ in self.scope()[0]}
            inspection = self.edge_inspection
            inspected = inspection is not None and inspection["id"] == element["id"]
            # Its ends as its held relationship's details name them (#1699), else drawn.
            stated = relationship.details()
            return presentation.evidence_details(
                element["kind"],
                stated.get("object_key") or names.get(element["source"]),
                stated.get("linked_object_key") or names.get(element["target"]),
                inspection["evidence"] if inspected else None)
        if self.screen.get("level") != "object":
            return None
        # The focused logical object as the map holds it (#1702), never its read row.
        name = f"{_CLAIM}{self.screen['claim_id']}"
        return (presentation.claim_details(self.map.object_named(name))
                if self.map.holds_object(name) else None)


class DataFlowReading(ObjectReading):
    """The architecture's operations and how data moves through them (#1642): a separate
    reading of the same canonical objects. It reaches an operation as the Object reading
    reaches it -- the estate, an area, its classes and their member rows -- and an
    operation's screen draws only what the index establishes: its declared inputs, the
    locals it assigns and what it returns as rows; each input or assigned local passed,
    exactly as written, into a resolved call as a line to the operation it reaches -- to
    the parameter a keyword names, else to that operation's panel. Operational flow is
    the Flow Charts reading's and is not drawn here; the selection stays the screen's
    (#1490)."""

    KIND: ClassVar[str] = "data_flow"
    LABEL: ClassVar[str] = "Data Flow"
    #: The operation screen's notice where the index states no data facts for it.
    NO_DATA_FACTS: ClassVar[str] = ("The index does not publish this operation's parameters, "
                                    "arguments, returns or assignments.")

    def focus(self, focus: dict[str, Any]) -> None:
        """The estate, an area, or one held operation's Data Flow, as the path names it.

        Raises:
            ConfigError: When the screen names nothing this map holds.
        """
        if str(focus.get("level") or "") != _OPERATION:
            super().focus(focus)
            return
        symbol = focus.get("code_symbol_id")
        name = f"{_SYMBOL}{symbol}"
        if symbol is None or not self.map.holds_object(name):
            raise ConfigError(f"The map has no screen {focus!r}.")
        operation = self.map.object_named(name)
        area_id = focus.get("area_id", self.screen.get("area_id"))
        self.screen = {"level": _OPERATION, "code_symbol_id": int(symbol),
                       **({"area_id": int(area_id)} if area_id is not None else {})}
        value = f"{_OPERATION}:{symbol}"
        at = next((i for i, step in enumerate(self.context_path) if step["value"] == value),
                  len(self.context_path))
        self.context_path = self.context_path[:at] + [{
            "value": value, "label": operation.qualified_name, "focus": dict(self.screen)}]
        self.edge_inspection = None

    def scope(self) -> tuple[list[_Mapped], list[_Mapped]]:
        """An operation's drawn panels and established lines; any other screen the Object
        reading's."""
        if self.screen.get("level") != _OPERATION:
            return super().scope()
        panels, lines = self._data_flow()
        return ([({"id": panel, "kind": "code", "label": label}, None)
                 for panel, label, *_ in panels],
                [({"id": line, "kind": "call", "source": source, "target": target}, None)
                 for line, source, target in lines])

    def holds(self, node_id: str) -> bool:
        """An operation screen holds its panels; any other screen as the Object reading."""
        if self.screen.get("level") != _OPERATION:
            return super().holds(node_id)
        return any(element["id"] == node_id for element, _ in self.scope()[0])

    def notice(self, screen: dict[str, Any]) -> str:
        """Why an operation's screen draws no data facts; otherwise the Object reading's."""
        if self.screen.get("level") == _OPERATION and not self._operation().data_facts_published:
            return self.NO_DATA_FACTS
        return super().notice(screen)

    def open(self, node_id: str) -> dict[str, Any] | None:
        """On an operation's screen a right-click selects; elsewhere the Object reading's."""
        if self.screen.get("level") != _OPERATION:
            return super().open(node_id)
        self.map.click(node_id)
        return None

    def double_click(self, node_id: str) -> dict[str, Any] | None:
        """A member row opens that operation's Data Flow; on an operation's screen a
        callee's panel opens its own Data Flow, the operation's own panel its physical
        Object Map (#1638), a row or line is selected. Any other node as the Object
        reading -- a logical object into its physical map, an area drilled into."""
        if self.screen.get("level") == _OPERATION:
            return self._operation_double_click(node_id)
        member = next((one for node in (self._context or {}).get("nodes") or []
                       for one in node.get("members") or [] if one["id"] == node_id), None)
        if member is not None and self.map.holds_object(node_id):
            self.map.focus(level=_OPERATION, code_symbol_id=int(member["code_symbol_id"]),
                           area_id=self.screen.get("area_id"))
            self.map.click(None)
            return None
        return super().double_click(node_id)

    def _operation_double_click(self, node_id: str) -> dict[str, Any] | None:
        """A double-click on an operation's screen (#1642)."""
        operation = self._operation()
        if node_id == f"{_SYMBOL}{operation.code_symbol_id}":
            owner = operation.owner_code_symbol_id or operation.code_symbol_id
            return {"identity": {"kind": "database_schema", "code_symbol_id": int(owner)}}
        callee = next((one for one in operation.outgoing
                       if one.target_code_symbol_id is not None
                       and f"{_SYMBOL}{one.target_code_symbol_id}" == node_id), None)
        if callee is None:
            # A row or a line: selected, never drilled.
            self.map.click(node_id)
            return None
        # The callee is held by the identity the relationship publishes for it (#1482 C1).
        self.map.hold_node({"id": node_id, "identity": {
            "dotted_identity": callee.target_identity,
            "code_symbol_id": callee.target_code_symbol_id}})
        self.map.focus(level=_OPERATION, code_symbol_id=int(callee.target_code_symbol_id),
                       area_id=self.screen.get("area_id"))
        self.map.click(None)
        return None

    def project(self) -> dict[str, Any]:
        """An operation's Data Flow; any other screen the Object reading's."""
        if self.screen.get("level") != _OPERATION:
            return super().project()
        presentation = MapPresentation(self.map, self.map.current_focus)
        panels, lines = self._data_flow()
        nodes, edges = presentation.data_flow(panels, lines)
        self._retain(presentation)
        return {"nodes": nodes, "edges": edges, "path": self.path(), "details": None,
                "legend": [], "selected": self._highlighted(presentation, nodes, edges)}

    def _operation(self) -> Any:
        """The focused operation: the map's held object of its published symbol."""
        return self.map.object_named(f"{_SYMBOL}{self.screen['code_symbol_id']}")

    def _data_flow(self) -> tuple[list[tuple[str, str, str, list[tuple[str, BaseMapObject]], Any]],
                                  list[tuple[str, str, str]]]:
        """What the index establishes for the focused operation (#1642): its panel -- its
        declared inputs, its assigned locals and its returns, each a fact (row id, kind,
        name, annotation) -- each resolved callee a value is passed to, exactly as
        written, with that callee's declared inputs as rows; and each such passing as a
        line. A line leaves only a row the index establishes as the value's one source:
        an input the operation never assigns, or a local it assigns that is no input. A
        name that is both is drawn as both rows and no line, since which of them reaches
        the call is not published. A keyword names the parameter it lands on; a
        positional argument reaches the callee, never a parameter the index does not
        bind it to. An assignment's value and a return's call are not published, so no
        line is drawn for them.

        Each fact is its held map object (#1700) -- a declared input its MapCodeParameter,
        an assigned local its MapLocalVariable (holding every assignment site of it), a
        return its MapReturnSite -- named by the row it is drawn as; each passing its held
        ArgumentPass. Each panel is ``(id, label, object_type, rows, returns)``: its rows
        ``(row id, held object)`` for the presentation to render, ``returns`` the
        operation's published returns annotation; each line ``(id, source, target)``."""
        operation = self._operation()
        owner = operation.map_identity
        own = f"{_SYMBOL}{operation.code_symbol_id}"
        rows: list[tuple[str, BaseMapObject]] = []
        inputs: dict[str, tuple[str, BaseMapObject]] = {}
        assigned: dict[str, tuple[str, BaseMapObject]] = {}
        for parameter in operation.parameters:
            row = f"{_INPUT}{operation.code_symbol_id}:{parameter.name}"
            held = self._hold_input(parameter, owner, row)
            rows.append((row, held))
            inputs.setdefault(held.name, (row, held))
        for local in MapLocalVariable.assigned_in(owner, operation.assignments):
            row = f"{_ASSIGNED}{operation.code_symbol_id}:{local.name}"
            held = self.map.hold_object(local, row)
            rows.append((row, held))
            assigned[held.name] = (row, held)
        # Each passed name's one established source; a name both input and assigned has none.
        sources = {name: one for name, one in (*inputs.items(), *assigned.items())
                   if not (name in inputs and name in assigned)}
        for site in operation.return_sites:
            if not site.has_value:
                continue
            row = f"{_RETURNED}{operation.code_symbol_id}:{site.ordinal}"
            rows.append((row, self.map.hold_object(replace(BaseMapObject.of(site), owner=owner),
                                                   row)))
        panels: dict[str, tuple[str, str, str, list[tuple[str, BaseMapObject]], Any]] = {
            own: (own, operation.dotted_identity, operation.symbol_kind, rows,
                  operation.returns_annotation)}
        lines: dict[str, tuple[str, str, str]] = {}
        for relationship in operation.outgoing:
            target = relationship.target_code_symbol_id
            if target is None:
                continue
            callee = f"{_SYMBOL}{target}"
            # The callee is a code symbol, as its operation is: its identity is the same kind.
            reached = replace(owner, id=int(target))
            named = {parameter.name: parameter for parameter in relationship.target_parameters}
            for argument in relationship.arguments:
                source = sources.get(argument.expression or "")
                if argument.argument_kind != _EXPRESSION or source is None:
                    continue
                if callee not in panels:
                    panels[callee] = (callee, relationship.target_identity,
                                      relationship.target_kind, [
                                          (row, self._hold_input(parameter, reached, row))
                                          for parameter in relationship.target_parameters
                                          for row in (f"{_INPUT}{target}:{parameter.name}",)],
                                      None)
                lands, landing = callee, reached
                if argument.keyword and argument.keyword in named:
                    lands = f"{_INPUT}{target}:{argument.keyword}"
                    landing = self._hold_input(named[argument.keyword], reached, lands).map_identity
                self.map.hold_relationship(ArgumentPass(
                    code_relationship_id=relationship.code_relationship_id, argument=argument,
                    from_end=source[1].map_identity, to_end=landing))
                line = f"{_PASSES}{source[0]}>{lands}"
                lines.setdefault(line, (line, source[0], lands))
        return list(panels.values()), list(lines.values())

    def _hold_input(self, parameter: Any, owner: Any, row: str) -> BaseMapObject:
        """A declared input as the map's one MapCodeParameter of its operation (#1700),
        named by the row it is drawn as."""
        return self.map.hold_object(replace(BaseMapObject.of(parameter), owner=owner), row)


class FlowReading(ReadingCommon):
    """An application's input flows, and a flow's indexed control flow (#1304)."""

    KIND: ClassVar[str] = "flow"
    LABEL: ClassVar[str] = "Flow Charts"
    READS: ClassVar[tuple[str, ...]] = ("flows", "flow_commands", "flow_operations",
                                        "flow_requests")
    OPENING: ClassVar[dict[str, Any]] = {"flow": None}
    #: An application's declared inputs (#1304): each kind, the read stating it, its id and
    #: its name -- the one statement of them, read here and by the Code Map's entry points.
    DECLARATIONS: ClassVar[tuple[tuple[str, str, str, str], ...]] = (
        ("command", "flow_commands", "application_command_id", "command_name"),
        ("request", "flow_requests", "application_request_id", "request_name"),
        ("operation", "flow_operations", "application_operation_id", "operation_name"))
    #: How each kind of declared input is named on a map.
    _DECLARATION_KINDS: ClassVar[dict[str, str]] = {
        "command": "CLI", "request": "Request", "operation": "Operation"}

    @classmethod
    def declaration_label(cls, kind: str, name: str) -> str:
        """A declared input's label: its kind and its declared name, e.g. ``CLI: index``."""
        return f"{cls._DECLARATION_KINDS[kind]}: {name}"

    def __init__(self, owner: ObjectMap, *, subject: dict[str, Any], control: Any,
                 read: dict[str, Any], database: DatabaseSchema | None,
                 index_installation: str, database_provider: str) -> None:
        """A flow reading of ``owner``, with the flow steps it reads on demand."""
        super().__init__(owner, subject=subject, control=control, read=read,
                         database=database, index_installation=index_installation,
                         database_provider=database_provider)
        #: The control-flow steps it has read through Control for the flows it showed:
        #: its own, never part of the map's read.
        self.flow_steps: list[dict[str, Any]] = []
        # An application's map (#1826) opens this reading on that application's inputs, as
        # its own focus answers an owned application -- not on the estate's applications.
        if self.subject.get("kind") == "application":
            self.focus({})

    def scope(self) -> tuple[list[_Mapped], list[_Mapped]]:
        """The flows, a flow's declarations, or its control-flow steps."""
        return self._flow_scope()

    def path(self) -> list[dict[str, Any]]:
        """Applications first -- unless the map is one application's -- then the
        traversed flows."""
        if self.subject.get("kind") == "application":
            return list(self.context_path)
        return [{"value": "flows", "label": "Applications", "focus": {"flow": None}},
                *self.context_path]

    def notice(self, screen: dict[str, Any]) -> str:
        """Why its screen is empty, or that its route is static and where its
        coverage is partial."""
        if not screen["nodes"]:
            return (_NO_FLOW_STEPS if self.screen.get("flow")
                    else _NO_FLOW_INPUTS if self.screen.get("application")
                    else _NO_FLOW_ENTRIES)
        partial = screen.get("coverage_status") == "partial"
        return " · ".join(
            ([_STATIC_ROUTE] if screen.get("process") else [])
            + ([_PARTIAL_COVERAGE.format(reason=screen.get("coverage_reason")
                                         or _UNSUPPORTED_CONSTRUCTS)] if partial else []))

    def open(self, node_id: str) -> dict[str, Any] | None:
        """A step or transition is selected; a node opens its indexed source file."""
        if self._selects_only(node_id):
            self.map.click(node_id)
            return None
        return self._flow_opening(node_id)

    def double_click(self, node_id: str) -> None:
        """A step or transition is selected; any other node it holds is drilled into."""
        if self._selects_only(node_id):
            self.map.click(node_id)
            return
        super().double_click(node_id)

    def focus(self, focus: dict[str, Any]) -> None:
        """Application declarations, proved operation branches, or exact function flow."""
        key = focus.get("flow")
        application = focus.get("application")
        owned_application = self.subject.get("application") if self.subject.get("kind") == "application" else None
        if owned_application:
            if application and application != owned_application:
                raise AppError("This map belongs to another application.")
            application = owned_application
        if not key:
            if application and not owned_application and not any(
                    f["entry_repository_key"] == application
                    for f in self.read.get("flows", [])):
                raise AppError(f"This map holds no application {application!r}.")
            self.screen = {"flow": None,
                               **({"application": application} if application else {})}
            self.context_path = ([{"value": f"{_APPLICATION}{application}", "label": application,
                                   "focus": dict(self.screen)}] if application else [])
        else:
            flow = self._flow(str(key))
            if flow is None:
                raise AppError(f"This map holds no flow {key!r}.")
            application = flow["entry_repository_key"]
            command_id = focus.get("command_id")
            operation_id = focus.get("operation_id")
            request_id = focus.get("request_id")
            if sum(v is not None for v in (command_id, operation_id, request_id)) > 1:
                raise AppError("Choose one CLI command, request, or operation.")
            bindings = [r for r in self.read.get("flow_commands", [])
                        if r["application_name"] == application
                        and r["application_command_id"] == command_id] if command_id is not None else []
            operations = [r for r in self.read.get("flow_operations", [])
                          if r["application_name"] == application
                          and r["application_operation_id"] == operation_id] if operation_id is not None else []
            requests = [r for r in self.read.get("flow_requests", [])
                        if r["application_name"] == application
                        and r["application_request_id"] == request_id] if request_id is not None else []
            if request_id is not None and not requests:
                raise AppError("This application holds no such request.")
            if command_id is not None and not bindings:
                raise AppError("This application declares no such command.")
            if operation_id is not None and not operations:
                raise AppError("This application declares no such operation.")
            symbol_id = focus.get("symbol")
            if symbol_id is not None:
                symbol_id = int(symbol_id)
                visited = any(step["focus"].get("symbol") == symbol_id
                              and step["focus"].get("flow") == key
                              for step in self.context_path)
                available = any(n.get("target_symbol_id") == symbol_id
                                or n.get("expand_symbol_id") == symbol_id
                                for n, _ in self._flow_scope()[0])
                if not visited and not available:
                    raise AppError(f"This flow holds no symbol {symbol_id!r}.")
            source_id = symbol_id if symbol_id is not None else flow.get("entry_code_symbol_id")
            source_ids = (sorted({r["code_symbol_id"] for r in bindings + operations + requests if r.get("code_symbol_id")})
                          if (command_id is not None or operation_id is not None or request_id is not None) and symbol_id is None else
                          [source_id] if source_id is not None else [])
            call_site = focus.get("call_site")
            if call_site is not None:
                visited = any(step["focus"].get("call_site") == call_site
                              and step["focus"].get("symbol") == symbol_id
                              for step in self.context_path)
                available_site = any(row.get("target_code_symbol_id") == symbol_id
                                     and self._flow_call_site(node["id"]) == call_site
                                     for node, row in self._flow_scope()[0] if row)
                if symbol_id is None or not (visited or available_site):
                    raise AppError("This flow does not hold that call-site context.")
            # Read each proved implementation through the shared Control (#1360).
            # A leaf row still carries its indexed source metadata.
            if self.control is not None and source_ids:
                steps = []
                for current_id in source_ids:
                    rows = [dict(row) for row
                            in self.control.object_map_flow_steps(current_id)]
                    if not rows:
                        raise AppError(f"The index no longer holds symbol {current_id!r}.")
                    steps.extend(rows)
                self.flow_steps = steps
            self.screen = {"flow": flow["flow_key"],
                               **({"command_id": command_id} if command_id is not None else {}),
                               **({"operation_id": operation_id}
                                  if operation_id is not None else {}),
                               **({"request_id": request_id} if request_id is not None else {}),
                               **({"symbol": symbol_id} if symbol_id is not None else {}),
                               **({"detail": True} if focus.get("detail") else {}),
                               **({"call_site": call_site} if call_site is not None else {})}
            base = [{"value": f"{_APPLICATION}{application}", "label": application,
                     "focus": {"application": application, "flow": None}},
                    {"value": f"{_FLOW}{key}", "label": flow.get("label") or key,
                     "focus": {"flow": key}}]
            if command_id is not None or operation_id is not None or request_id is not None:
                base = base[:1]  # A declared operation does not require visiting main first.
                declaration = (bindings or operations or requests)[0]
                declaration_focus = {k: v for k, v in self.screen.items()
                                     if k not in ("symbol", "call_site", "detail")}
                base.append({"value": f"declaration:{command_id}:{operation_id}:{request_id}",
                             "label": declaration.get("command_name") or declaration.get("operation_name") or declaration["request_name"],
                             "focus": declaration_focus})
            if symbol_id is None:
                self.context_path = base
                if self.screen.get("detail"):
                    self.context_path.append({
                        "value": f"detail:{key}:{command_id}:{operation_id}:{request_id}",
                        "label": "Function detail", "focus": dict(self.screen)})
            else:
                source = next((r for r in self.flow_steps
                               if r.get("code_symbol_id") == symbol_id), {})
                value = (f"{_SYMBOL}{symbol_id}:{call_site['caller_symbol_id']}:{call_site['node_key']}"
                         if call_site else f"{_SYMBOL}{symbol_id}")
                if self.screen.get("detail"):
                    value += ":detail"
                path = self.context_path if any(
                    step["focus"].get("flow") == key
                    and step["focus"].get("command_id") == command_id
                    and step["focus"].get("operation_id") == operation_id
                    and step["focus"].get("request_id") == request_id
                    for step in self.context_path) else base
                at = next((i for i, step in enumerate(path) if step["value"] == value), len(path))
                self.context_path = path[:at] + [{"value": value,
                                                  "label": source.get("dotted_identity") or value,
                                                  "focus": dict(self.screen)}]
        self.edge_inspection = None

    def _flow(self, key: str) -> dict[str, Any] | None:
        """The discovered application entry ``key`` names, or None."""
        return next((f for f in self.read.get("flows", []) if f.get("flow_key") == key), None)

    def holds(self, node_id: str) -> bool:
        """Whether the flows screen or the focused flow's chart holds the node."""
        return any(element["id"] == node_id for element, _ in self._flow_scope()[0])

    def drill(self, node_id: str) -> None:
        """Declarations use proved guards; calls retain their exact continuation."""
        element = next((n for n, _ in self._flow_scope()[0] if n["id"] == node_id), {})
        if node_id.startswith(_APPLICATION):
            self.map.focus(application=node_id[len(_APPLICATION):])
        elif element.get("declaration_kind"):
            self.map.focus(flow=element["flow_key"],
                           **{f"{element['declaration_kind']}_id": element["declaration_id"]})
        elif node_id.startswith(_FLOW):
            self.map.focus(flow=node_id[len(_FLOW):])
        else:
            context = {k: v for k, v in self.screen.items()
                       if k in ("flow", "command_id", "operation_id", "request_id", "detail")}
            if element.get("expand_symbol_id") is not None:
                # Detail of an input's root keeps its input constraint. Passing
                # that dispatcher as a callee would reopen the entire app.
                input_root = (self.screen.get("symbol") is None and
                              any(k in self.screen for k in ("command_id", "request_id")))
                self.map.focus(**{k: v for k, v in context.items() if k != "detail"},
                               **({} if input_root else {"symbol": element["expand_symbol_id"]}), detail=True,
                               **({"call_site": self.screen["call_site"]} if self.screen.get("call_site") else {}))
            elif element.get("target_symbol_id") is not None:
                self.map.focus(**context, symbol=element["target_symbol_id"],
                               call_site=self._flow_call_site(node_id))
            elif element.get("kind") in ("call", "activity_boundary"):
                raise AppError("The index does not resolve this call's destination.")

    def _flow_call_site(self, node_id: str) -> dict[str, Any] | None:
        """Exact indexed caller/call/continuations, as transient navigation context."""
        nodes, edges = self._flow_scope_raw()
        row = next((row for node, row in nodes if node["id"] == node_id), None)
        if not row or row.get("kind") != "call":
            return None
        return {"caller_symbol_id": row["code_symbol_id"], "node_key": row["node_key"],
                "code_edge_id": row.get("code_edge_id"), "repository_key": row["repository_key"],
                "relative_path": row["relative_path"], "source_line": row.get("source_line"),
                "source_column": row.get("source_column"),
                "continuations": [{"node_key": evidence["to_key"], "kind": evidence["transition_kind"]}
                                  for edge, evidence in edges if edge["source"] == node_id]}

    def _flow_opening(self, node_id: str) -> dict[str, Any] | None:
        """What a right-click on a flow-chart node opens: a symbol's indexed source
        file, as its canonical identity; a flow opens nothing; a boundary has no file.

        Raises:
            AppError: When the node is absent or an indexing boundary.
        """
        pair = next(((n, row) for n, row in self._flow_scope()[0] if n["id"] == node_id), None)
        if pair is None:
            raise AppError(f"The map has no node {node_id!r}.")
        element, evidence = pair
        # An application (#1703) is a held object with no evidence row: it opens nothing.
        if isinstance(evidence, MapApplication):
            return None
        evidence = evidence or {}
        target = bool(evidence.get("target_relative_path") and evidence.get("target_start_line"))
        repository = (evidence.get("target_source_repository") if target else None) or element.get("repository_key") or evidence.get("repository_key")
        path = evidence.get("target_relative_path") if target else element.get("relative_path") or evidence.get("relative_path")
        line = evidence.get("target_start_line") if target else evidence.get("source_line")
        if path and repository:
            return self.map.hold_file(MapFile(f"{repository}/{path}")).opening(line)
        if element["kind"] == "boundary":
            raise AppError("This boundary is where the index stops: it names no source file.")
        return None

    def _flow_scope_raw(self) -> tuple[list[_Mapped], list[_Mapped]]:
        """Declarations or indexed control-flow nodes/transitions beside their evidence."""
        key = self.screen.get("flow")
        if not key:
            flows = self.read.get("flows", [])
            application = self.screen.get("application")
            if not application:
                # Each application its one held MapApplication (#1703), named by its node.
                held = [self.map.hold_object(one, f"{_APPLICATION}{one.repository_key}")
                        for one in MapApplication.of_flows(flows)]
                return [({"id": f"{_APPLICATION}{one.repository_key}", "kind": "flow",
                          "label": one.repository_key, "role": ""}, one) for one in held], []
            if not any(f["entry_repository_key"] == application for f in flows):
                return [({"id": f"boundary:inputs:{application}", "kind": "boundary",
                          "label": "This application is not present in the code index", "role": "boundary"},
                         {"resolution": "application_not_indexed"})], []
            declarations: dict[str, _Mapped] = {}
            for kind, read, id_key, name_key in self.DECLARATIONS:
                for row in self.read.get(read, []):
                    if row["application_name"] != application:
                        continue
                    identity = f"{kind}:{row[id_key]}"
                    existing = declarations.get(identity)
                    resolved = bool(row.get("code_symbol_id")) or bool(existing and not existing[0]["role"])
                    declarations[identity] = ({"id": identity, "kind": "flow", "label": self.declaration_label(kind, row[name_key]),
                        "role": "" if resolved else "unresolved", "declaration_kind": kind,
                        "declaration_id": row[id_key], "flow_key": next(
                            f["flow_key"] for f in flows if f["entry_repository_key"] == application)}, row)
            if declarations:
                return list(declarations.values()), []
            return [({"id": f"boundary:inputs:{application}", "kind": "boundary",
                      "label": "No indexed CLI commands or requests", "role": "boundary"},
                     {"resolution": "input_bindings_not_published"})], []
        operation_symbol = None
        if (self.screen.get("operation_id") is not None
                and self.screen.get("symbol") is None):
            implementations = {r.get("code_symbol_id") for r in self.read.get("flow_operations", [])
                               if r["application_operation_id"] == self.screen["operation_id"]
                               and r.get("code_symbol_id") is not None}
            if len(implementations) == 1:
                operation_symbol = next(iter(implementations))
            else:
                return [({"id": f"boundary:operation:{self.screen['operation_id']}", "kind": "boundary",
                          "label": "No indexed declaration-to-implementation binding", "role": "boundary"},
                         {"resolution": "dynamic_operation_binding_unproved"})], []
        if (self.screen.get("command_id") is not None or self.screen.get("request_id") is not None) and self.screen.get("symbol") is None:
            return self._command_flow_scope()
        flow = self._flow(str(key)) or {}
        symbol_id = self.screen.get(
            "symbol", operation_symbol or flow.get("entry_code_symbol_id"))
        if symbol_id is None:
            return [({"id": f"{_BOUNDARY}{key}:entry", "kind": "boundary",
                      "label": flow.get("entry_identity") or key, "role": "boundary"},
                     {"resolution": "declared_entry_not_indexed"})], []
        nodes: dict[str, _Mapped] = {}
        edges: dict[str, _Mapped] = {}
        for row in self.flow_steps:
            if row.get("code_symbol_id") != symbol_id:
                continue
            if row.get("node_key") is None:
                identity = f"{_BOUNDARY}{key}:coverage:{symbol_id}"
                nodes[identity] = ({"id": identity, "kind": "boundary",
                    "label": "Control-flow evidence is not published for this symbol",
                    "role": "boundary", "repository_key": row["repository_key"],
                    "relative_path": row["relative_path"]}, row)
                continue
            identity = f"control:{symbol_id}:{row['node_key']}"
            nodes[identity] = (self._flow_node(row), row)
            if row.get("to_key"):
                target = f"control:{symbol_id}:{row['to_key']}"
                transition = row["transition_kind"]
                edge_id = f"transition:{identity}:{transition}:{target}"
                edges[edge_id] = ({"id": edge_id, "kind": "transition", "label": transition,
                                   "source": identity, "target": target}, row)
        if not nodes:
            return [({"id": f"{_BOUNDARY}{key}:coverage:{symbol_id}", "kind": "boundary",
                      "label": "Control-flow evidence is not published for this symbol",
                      "role": "boundary"}, {"resolution": "control_flow_not_published"})], []
        return list(nodes.values()), list(edges.values())

    def _command_flow_scope(self) -> tuple[list[_Mapped], list[_Mapped]]:
        """Each proved guard's true branch, never a guessed command-handler call."""
        request = self.screen.get("request_id") is not None
        command_id = self.screen["request_id" if request else "command_id"]
        bindings = [r for r in self.read.get(
                        "flow_requests" if request else "flow_commands", [])
                    if r["application_request_id" if request else "application_command_id"] == command_id]
        nodes: dict[str, _Mapped] = {}
        edges: dict[str, _Mapped] = {}
        rows = self.flow_steps
        for binding in bindings:
            symbol_id = binding.get("code_symbol_id")
            if symbol_id is None:
                continue
            scope = [r for r in rows if r.get("code_symbol_id") == symbol_id]
            guard = binding["node_key"]
            entry_branch = binding.get("request_branch", "true") if request else "true"
            outgoing: dict[str, list[dict[str, Any]]] = {}
            for row in scope:
                if row.get("to_key"):
                    outgoing.setdefault(row["node_key"], []).append(row)
            root = next((r for r in scope if r.get("node_key") == guard), {})
            # A channel request ends at the next receive, rather than including
            # every other request on the following dispatch iteration.
            receive_loops = {r["node_key"] for r in scope if request and r.get("kind") == "loop"
                             and r.get("source_line", 0) <= root.get("source_line", -1)
                             and r.get("end_line", 0) >= root.get("end_line", -1)}
            def continuations(node_key):
                candidates = outgoing.get(node_key, [])
                selected = binding["request_name"] if request else None
                values = next((r.get("commands") for r in candidates if r.get("commands")), [])
                if request and any(v.startswith(("request:", "request-false:")) for v in values):
                    negative = any(v.startswith("request-false:") for v in values)
                    matched = ("request-false:" if negative else "request:") + selected in values
                    branch = "false" if matched == negative else "true"
                    return [r["to_key"] for r in candidates if r["transition_kind"] == branch]
                return [r["to_key"] for r in candidates]
            pending = [r["to_key"] for r in outgoing.get(guard, [])
                       if r["transition_kind"] == entry_branch or root.get("kind") == "entry"]
            reached = {guard}
            while pending:
                current = pending.pop()
                if current in reached or current in receive_loops:
                    continue
                reached.add(current)
                pending.extend(continuations(current))
            for row in scope:
                node_key = row.get("node_key")
                if node_key not in reached:
                    continue
                identity = f"control:{symbol_id}:{node_key}"
                returns = [r for r in outgoing.get(node_key, [])
                           if r["to_key"] in receive_loops and r["to_key"] in continuations(node_key)
                           and (node_key != guard or r["transition_kind"] == entry_branch)]
                nodes[identity] = ({**self._flow_node(row),
                                    **({"operation_root": True} if node_key == guard else {})},
                                   {**row, **({"request_return_evidence": returns} if returns else {})})
                if row.get("to_key") in reached and row["to_key"] in continuations(node_key) and (node_key != guard or row["transition_kind"] == entry_branch or root.get("kind") == "entry"):
                    target = f"control:{symbol_id}:{row['to_key']}"
                    edge_id = f"transition:{identity}:{row['transition_kind']}:{target}"
                    edges[edge_id] = ({"id": edge_id, "kind": "transition", "label": row["transition_kind"],
                                      "source": identity, "target": target}, row)
        if not nodes:
            return [({"id": f"boundary:command:{command_id}", "kind": "boundary", "role": "boundary",
                      "label": "No indexed declaration-to-implementation binding"},
                     {"resolution": "command_binding_unproved"})], []
        return list(nodes.values()), list(edges.values())

    @staticmethod
    def _flow_node(row: dict[str, Any]) -> dict[str, Any]:
        return {"id": f"control:{row['code_symbol_id']}:{row['node_key']}", "kind": row["kind"],
                "label": str(row.get("text") or row["kind"]),
                "role": "entry" if row["kind"] == "entry" else
                        "unresolved" if row["kind"] == "call" and row.get("target_code_symbol_id") is None else "",
                "repository_key": row["repository_key"], "relative_path": row["relative_path"],
                "target_symbol_id": row.get("target_code_symbol_id"),
                "owner_keys": row.get("target_owner_keys") or row.get("source_owner_keys") or [],
                "target_repository_key": row.get("target_repository_key")}

    def _flow_scope(self) -> tuple[list[_Mapped], list[_Mapped]]:
        nodes, edges = self._flow_scope_raw()
        if not self.screen.get("flow") or self.screen.get("detail"):
            return nodes, edges
        bindings = [r for r in self.read.get("flow_commands", [])
                    if r["application_command_id"] == self.screen.get("command_id")]
        bindings += [r for r in self.read.get("flow_operations", [])
                     if r["application_operation_id"] == self.screen.get("operation_id")]
        bindings += [r for r in self.read.get("flow_requests", [])
                     if r["application_request_id"] == self.screen.get("request_id")]
        title = bindings[0].get("description") if bindings and self.screen.get("symbol") is None else None
        return self._flow_activities(nodes, edges, title=title,
                                     completion_label=_FLOW_AWAIT if self.screen.get("request_id") is not None else None)

    @staticmethod
    def _flow_activities(nodes: list[_Mapped], edges: list[_Mapped], *,
                         title: str | None = None, completion_label: str | None = None) -> tuple[list[_Mapped], list[_Mapped]]:
        """Object interactions and subprocesses connected by indexed normal paths.

        Object construction, decisions and explicit refusals stay visible.
        Predicate/argument calls and implementation statements remain arrow
        witnesses, not invented activities. Incidental exception fanout and the
        full source CFG stay accessible through the detail node. This does not infer call order
        from lines, classify domain objects by spelling or execute scanned code.
        """
        if not any(row and row.get("code_symbol_id") for _, row in nodes):
            return nodes, edges
        by_id = {node["id"]: (node, row) for node, row in nodes}
        scopes = sorted({row["code_symbol_id"] for _, row in nodes if row and row.get("code_symbol_id")})
        projected_nodes: list[_Mapped] = []
        projected_edges: list[_Mapped] = []
        for symbol_id in scopes:
            scope = {key: pair for key, pair in by_id.items()
                     if pair[1] and pair[1].get("code_symbol_id") == symbol_id}
            if not any(node["kind"] == "entry" or node.get("operation_root")
                       for node, _ in scope.values()):
                projected_nodes.extend(scope.values())
                continue
            if not all("parameter_names" in row for _, row in scope.values()):
                projected_nodes.append(({"id": f"operation-metadata:{symbol_id}", "kind": "activity_boundary",
                    "label": "Operation declaration metadata is not published", "role": "boundary",
                    "expand_symbol_id": symbol_id}, {"resolution": "operation_metadata_not_published"}))
                continue
            scoped_edges = list(edges)
            if completion_label:
                # The request scope deliberately cuts the edge back to receive.
                # Show that witnessed boundary as an end event, not a function exit.
                cuts = [(key, witness) for key, (_, row) in scope.items()
                        for witness in row.get("request_return_evidence", [])]
                if cuts:
                    completion = f"request-return:{symbol_id}"
                    scope[completion] = ({"id": completion, "kind": "exit", "label": completion_label},
                        {**cuts[0][1], "kind": "request_return", "text": completion_label})
                    for key, row in cuts:
                        scoped_edges.append(({"id": f"request-return:{key}", "kind": "transition",
                                              "label": "next", "source": key, "target": completion}, row))
            adjacency: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
            failure_edges = []
            for edge, evidence in scoped_edges:
                if edge["source"] not in scope or edge["target"] not in scope:
                    continue
                if edge["label"] == "exception":
                    failure_edges.append(evidence)
                adjacency.setdefault(edge["source"], []).append((edge, evidence))
            exits = {key for key, (node, _) in scope.items() if node["kind"] in ("exit", "exception_exit")}
            roots = [key for key, (node, _) in scope.items()
                     if node["kind"] == "entry" or node.get("operation_root")]
            reached = set(roots)
            pending = list(roots)
            while pending:
                for edge, _ in adjacency.get(pending.pop(), []):
                    if edge["target"] not in reached:
                        reached.add(edge["target"])
                        pending.append(edge["target"])
            # A handled request returns to the next channel receive, where its
            # scoped graph stops. It need not reach the serving function's exit.
            # Keep every reachable activity, including non-returning loops.
            successful = reached
            visible: dict[str, _Mapped] = {}
            conditions = [row for node, row in scope.values() if node["kind"] in ("condition", "loop")]
            calls = [row for node, row in scope.values() if node["kind"] == "call"]
            expressions = [row for node, row in scope.values() if node["kind"] == "boundary"]
            refusals = [row for node, row in scope.values() if node["kind"] == "raise"]

            def span(row):
                return ((row.get("source_line", 0), row.get("source_column", 0)),
                        (row.get("end_line", 0), row.get("end_column", 0)))

            for key, (node, row) in scope.items():
                if key not in successful:
                    continue
                if key in roots:
                    visible[key] = ({**node, "kind": "activity_entry", "label": title or row.get("text")
                                     or row.get("qualified_name"), "target_symbol_id": None}, row)
                elif key in exits:
                    visible[key] = ({**node, "kind": "activity_exit",
                                     "label": "Failure / refusal to caller" if node["kind"] == "exception_exit"
                                     else completion_label if row.get("kind") == "request_return" else "Return to caller"}, row)
                elif node["kind"] in ("condition", "loop", "raise", "context_enter", "cleanup"):
                    visible[key] = (dict(node), row)
                elif node["kind"] == "call":
                    start, end = span(row)
                    if any(span(parent)[0] <= start and end <= span(parent)[1]
                           for parent in conditions + refusals):
                        continue
                    if row.get("target_symbol_kind") != "class" and any(
                            span(parent)[0] <= start and end <= span(parent)[1]
                            and span(parent) != (start, end) for parent in calls):
                        continue
                    reference = str(row.get("callee_reference") or "")
                    receiver = reference.partition(".")[0] if "." in reference else None
                    on_input = receiver in row["parameter_names"]
                    target_kind = row.get("target_symbol_kind")
                    if not on_input and target_kind != "class" and any(
                            span(parent)[0] <= start and end <= span(parent)[1] for parent in expressions):
                        continue  # Expression mechanics remain in the indexed path witness.
                    if row.get("target_code_symbol_id") is not None:
                        if target_kind not in ("function", "method", "class"):
                            continue
                        name = row.get("target_symbol_name") or row.get("target_identity") or row["text"]
                        label = row.get("target_label") or name
                        if row.get("target_owner_name"):
                            method = f"{row['target_owner_name']}.{name}"
                            label = method
                        elif label == name or label == row.get("target_identity"):
                            label = str(name).replace("_", " ").strip()
                        if target_kind == "class":
                            label = f"Create {row.get('target_identity') or name}"
                        kind = "activity" if target_kind in ("function", "class") or on_input else "support_activity"
                        visible[key] = ({**node, "kind": kind, "label": label,
                                         **({"receiver": receiver} if on_input else {})}, row)
                    elif row.get("resolution") != "semantic_standard_library":
                        visible[key] = ({**node, "kind": "activity_boundary", "role": "boundary",
                                         "label": reference or "Unresolved application call",
                                         **({"receiver": receiver} if on_input else {})}, row)
            # Each arrow has an actual indexed witness through hidden nodes.
            # Do not enumerate all branch combinations or mix caller contexts.
            for source in visible:
                todo = [(edge["target"], [evidence]) for edge, evidence in adjacency.get(source, [])]
                visited = set()
                witnessed = set()
                while todo:
                    current, witness = todo.pop(0)
                    if current not in successful:
                        continue
                    branch = witness[0].get("transition_kind") if visible[source][0]["kind"] in ("condition", "loop") else None
                    route = (current, branch)
                    if current in visible:
                        if route not in witnessed:
                            identity = f"activity-path:{source}:{branch or 'next'}:{current}"
                            partial = any(row.get("kind") == "boundary" or row.get("transition_kind") == "unknown"
                                          for row in witness)
                            exceptional = any(row.get("transition_kind") == "exception" for row in witness)
                            label = branch if branch in ("true", "false", "iterate", "done") else "exception" if exceptional else ""
                            projected_edges.append(({"id": identity, "kind": "transition",
                                "label": label or ("partial" if partial else ""),
                                "source": source, "target": current}, {"transition_evidence": witness,
                                "evidence_scope": "One indexed normal-path witness; full alternatives are in function detail"}))
                            witnessed.add(route)
                        continue
                    if route in visited:
                        continue
                    visited.add(route)
                    todo.extend((edge["target"], witness + [evidence])
                                for edge, evidence in adjacency.get(current, []))
            # Native compound nodes group operations on the same formal input.
            # They assert no runtime identity or extra domain object.
            participants: dict[str, _Mapped] = {}
            for key, (node, evidence) in list(visible.items()):
                receiver = node.get("receiver")
                if not receiver:
                    continue
                group_id = f"participant:{symbol_id}:{receiver}"
                names = evidence["parameter_names"]
                annotations = evidence.get("parameter_annotations") or []
                position = names.index(receiver)
                annotation = annotations[position] if position < len(annotations) else ""
                participants.setdefault(group_id, ({"id": group_id, "kind": "participant",
                    "label": f"{receiver}: {annotation}" if annotation else receiver,
                    "repository_key": evidence.get("repository_key"),
                    "relative_path": evidence.get("relative_path")},
                    {**evidence, "receiver": receiver, "annotation": annotation,
                     "ordinal": position, "operations": []}))
                participants[group_id][1]["operations"].append({
                    "operation": evidence.get("target_identity"), "call": evidence.get("text"),
                    "source_line": evidence.get("source_line"), "code_edge_id": evidence.get("code_edge_id")})
                visible[key] = ({**node, "parent": group_id}, evidence)
            projected_nodes.extend(visible.values())
            projected_nodes.extend(sorted(participants.values(), key=lambda pair: pair[1]["ordinal"]))
            for index, (node, evidence) in enumerate(projected_nodes):
                if node["id"] not in roots:
                    continue
                projected_nodes[index] = ({**node, "expand_symbol_id": symbol_id},
                    {**evidence, "failure_edges": failure_edges, "implementation_nodes": len(scope),
                     "reading": "Operation flow; double-click the entry for detailed function control flow"})
        return projected_nodes, projected_edges

    @staticmethod
    def _process_reading(elements: list[_Mapped], relations: list[_Mapped]) -> dict[str, Any]:
        """Choose a source-witnessed backbone, never an observed/dominant variant.

        Condense loops before ranking paths so cycles cannot increase their own
        score. Prefer distinct domain responsibilities, then fewer steps; repeated
        accessor calls cannot make a branch more important. Alternatives remain in
        the projection and can be revealed without changing the layout.
        """
        nodes = {n["id"]: (n, row or {}) for n, row in elements if n["kind"] != "participant"}
        failure = {key for key, (n, row) in nodes.items()
                   if n["kind"] in ("raise", "exception_exit") or row.get("kind") == "exception_exit"}
        outgoing = {key: [] for key in nodes}
        incoming = {key: [] for key in nodes}
        exceptional = set()
        all_outgoing = {key: [] for key in nodes}
        for edge, row in relations:
            a, b = edge["source"], edge["target"]
            is_exception = edge.get("label") == "exception" or any(
                step.get("transition_kind") == "exception" for step in (row or {}).get("transition_evidence", []))
            if is_exception:
                exceptional.add(edge["id"])
            if a in nodes and b in nodes:
                all_outgoing[a].append(b)
                if not is_exception:
                    outgoing[a].append(b)
                    incoming[b].append(a)
        normal_reached = {key for key, (node, _) in nodes.items()
                          if node["kind"] in ("activity_entry", "entry") or node.get("operation_root")}
        pending = list(normal_reached)
        while pending:
            for target in outgoing[pending.pop()]:
                if target not in normal_reached:
                    normal_reached.add(target)
                    pending.append(target)
        exception_reached = {edge["target"] for edge, _ in relations if edge["id"] in exceptional}
        pending = list(exception_reached)
        while pending:
            for target in all_outgoing.get(pending.pop(), []):
                if target not in exception_reached:
                    exception_reached.add(target)
                    pending.append(target)
        failure |= exception_reached - normal_reached
        ends = {key for key, (n, _) in nodes.items()
                if key not in failure and (n["kind"] in ("activity_exit", "exit") or not outgoing[key])}
        success = set(ends)
        pending = list(ends)
        while pending:
            for key in incoming[pending.pop()]:
                if key not in success and key not in failure:
                    success.add(key)
                    pending.append(key)
        # A branch leading exclusively to refusal is a failure route as well.
        failure_reached = set(failure)
        pending = list(failure)
        while pending:
            for key in incoming[pending.pop()]:
                if key not in failure_reached:
                    failure_reached.add(key)
                    pending.append(key)
        failure |= failure_reached - success
        allowed = set(nodes) - failure
        seen, order = set(), []
        for root in sorted(allowed):
            stack = [(root, False)]
            while stack:
                key, finish = stack.pop()
                if finish:
                    order.append(key)
                elif key not in seen:
                    seen.add(key)
                    stack.append((key, True))
                    stack.extend((target, False) for target in outgoing[key]
                                 if target in allowed and target not in seen)
        components, membership = [], {}
        for root in reversed(order):
            if root in membership:
                continue
            number = len(components)
            component, stack = [], [root]
            membership[root] = number
            while stack:
                key = stack.pop()
                component.append(key)
                for before in incoming[key]:
                    if before in allowed and before not in membership:
                        membership[before] = number
                        stack.append(before)
            components.append(component)
        links = {i: set() for i in range(len(components))}
        indegree = {i: 0 for i in links}
        for key in allowed:
            for target in outgoing[key]:
                if target in allowed and membership[key] != membership[target]:
                    links[membership[key]].add(membership[target])
        for targets in links.values():
            for target in targets:
                indegree[target] += 1
        def responsibilities(component):
            owners = set()
            for key in component:
                node = nodes[key][0]
                if node.get("receiver"):
                    owners.add("input:" + node["receiver"])
                else:
                    owners.update(node.get("owner_keys") or [])
                    if not node.get("owner_keys") and node.get("target_symbol_id") is not None:
                        owners.add("callable:" + str(node["target_symbol_id"]))
            return frozenset(owners)
        roots = {membership[key] for key, (node, _) in nodes.items() if key in allowed
                 and (node["kind"] in ("activity_entry", "entry") or node.get("operation_root"))}
        if not roots:
            roots = {i for i in indegree if not indegree[i]}
        scores = {i: (responsibilities(components[i]), -len(components[i])) for i in roots}
        previous = {}
        pending = sorted(i for i in indegree if not indegree[i])
        while pending:
            at = pending.pop(0)
            for target in sorted(links[at]):
                if at in scores:
                    proposed = (scores[at][0] | responsibilities(components[target]),
                                scores[at][1] - len(components[target]))
                    rank = lambda score: (len(score[0]), score[1])
                    if target not in scores or rank(proposed) > rank(scores[target]):
                        scores[target], previous[target] = proposed, at
                indegree[target] -= 1
                if not indegree[target]:
                    pending.append(target)
        destinations = {membership[key] for key in ends if key in membership} & scores.keys()
        if not destinations:
            destinations = set(scores)
        chosen = []
        if destinations:
            at = max(sorted(destinations), key=lambda i: (len(scores[i][0]), scores[i][1]))
            while True:
                chosen.append(at)
                if at not in previous:
                    break
                at = previous[at]
            chosen.reverse()
        primary = {key for component in chosen for key in components[component]}
        pairs = set(zip(chosen, chosen[1:]))
        node_roles = {key: "failure" if key in failure else "primary" if key in primary else "alternative"
                      for key in nodes}
        for node, _ in elements:
            if node["kind"] == "participant":
                children = [node_roles[n["id"]] for n, _ in elements if n.get("parent") == node["id"]]
                node_roles[node["id"]] = ("primary" if "primary" in children else
                                          "failure" if children and all(r == "failure" for r in children) else "alternative")
        edge_roles = {}
        for edge, row in relations:
            a, b = edge["source"], edge["target"]
            if edge["id"] in exceptional or a in failure or b in failure:
                role = "failure"
            elif a in primary and b in primary and (membership[a] == membership[b] or
                                                      (membership[a], membership[b]) in pairs):
                role = "primary"
            else:
                role = "alternative"
            edge_roles[edge["id"]] = role
        return {"basis": "static", "nodes": node_roles, "edges": edge_roles,
                "order": [key for component in chosen for key in sorted(components[component])],
                "alternative_count": sum(role == "alternative" for role in edge_roles.values()),
                "failure_count": sum(role == "failure" for role in edge_roles.values()),
                "measurements": None}

    def project(self) -> dict[str, Any]:
        """The flows screen, or the focused flow's chart, with what each draws."""
        elements, relations = self._flow_scope()
        nodes = [dict(element) for element, _ in elements]
        edges = [{**relation, "weight": 1}
                 for relation, row in relations]
        # Coverage is a flow chart's evidence; an application (#1703) is a held object.
        coverage = [row for _, row in elements
                    if row and not isinstance(row, MapApplication) and row.get("coverage_status")]
        partial = [row for row in coverage if row["coverage_status"] == "partial"]
        process = self._process_reading(elements, relations) if self.screen.get("flow") and not self.screen.get("detail") else None
        presentation = MapPresentation(self.map, self.map.current_focus)
        # A request's returns await its next request (#1552): the reading's state.
        awaiting = ({element["id"] for element, row in elements
                     if (row or {}).get("kind") == "request_return"}
                    if self.screen.get("request_id") is not None else set())
        nodes = presentation.flow_chart(nodes, process, awaiting)
        path = self.path()
        scope_key = lambda focus: json.dumps([self.subject, focus], sort_keys=True, separators=(",", ":"))
        current = scope_key(self.screen)
        ancestors = [{"key": scope_key(step["focus"]), "value": step["value"], "label": step["label"]}
                     for step in path if step["focus"].get("flow") and scope_key(step["focus"]) != current]
        details = self._flow_details(presentation)
        selected = self._highlighted(presentation, nodes, edges)
        return {"nodes": nodes, "edges": edges, "path": path,
                "process": process, "selected": selected,
                "view": {"key": current, "label": path[-1]["label"] if path else "Process",
                         "ancestors": ancestors if self.screen.get("symbol") is not None or self.screen.get("detail") else []},
                "details": details,
                "legend": presentation.flow_legend(self.map.current_focus),
                "coverage_status": "partial" if partial else "complete" if coverage else None,
                "coverage_reason": "; ".join(sorted({str(row["coverage_reason"]) for row in partial
                                                     if row.get("coverage_reason")})) or None}

    def _flow_details(self, presentation: MapPresentation) -> dict[str, Any] | None:
        """Source evidence for the selected step / transition, as presentation draws it;
        no behavioural inference. Nothing selected: the call site the screen drilled from."""
        elements, relations = self._flow_scope()
        selected = self.map.selection_in({e["id"] for e, _ in elements}
                                          | {r["id"] for r, _ in relations})
        if selected is None:
            site = self.screen.get("call_site")
            return presentation.call_site_details(site) if site else None
        pair = next(((e, row) for e, row in elements if e["id"] == selected), None)
        if pair is None:
            relation, row = next((e, r) for e, r in relations if e["id"] == selected)
            names = {e["id"]: e.get("label") for e, _ in elements}
            return presentation.transition_details(relation, row, names)
        element, row = pair
        return presentation.flow_element_details(element, row or {})


class SchemaReading(ReadingCommon):
    """One database schema: its overview, an object's focused context, a column's
    lineage -- screens of this one reading, never further readings."""

    KIND: ClassVar[str] = "schema"
    LABEL: ClassVar[str] = "Schema Map"
    NOTHING_PUBLISHED: ClassVar[str] = "No objects are available for this map."
    #: How far a double-clicked column's lineage reaches (#1426): all of it -- no
    #: depth (the user's ruling, 2026-11-18, replacing 3 graph edges).
    COLUMN_FOCUS_DEPTH: ClassVar[int | None] = None
    #: The members whose full lineage the AI may read from the map (#1429): what
    #: #1425's derivation graph holds -- a column, a transform, a routine's parameter.
    LINEAGE_MEMBERS: ClassVar[tuple[str, ...]] = ("column", "transform", "parameter")
    #: Its screen opens on no object; nothing is open -- the opened list the map holds.
    OPENING: ClassVar[dict[str, Any]] = {}

    def __init__(self, owner: ObjectMap, *, subject: dict[str, Any], control: Any,
                 read: dict[str, Any], database: DatabaseSchema | None,
                 index_installation: str, database_provider: str) -> None:
        """A schema reading of ``owner``, with the schema it reads and the index
        context its table-context read names, its focused-context and lineage state."""
        super().__init__(owner, subject=subject, control=control, read=read,
                         database=database, index_installation=index_installation,
                         database_provider=database_provider)
        #: The schema the map reads -- the map's own DatabaseSchema, read-only here.
        self.database = database
        #: The installation and provider the map was opened with: its context read's.
        self.index_installation = index_installation
        self.database_provider = database_provider
        # It opens with nothing open: the map holds that, as every opened list (#1488 D).
        owner.hold_lists({"opened": []})
        #: The focused object's indexed neighbourhood (#1426), as its read answered.
        self.table_context: dict[str, Any] | None = None
        #: Each pressed circle's first generation (#1571), by the name it is pressed by:
        #: its object's relations, all of them, one generation -- read once when pressed,
        #: dropped when released or the screen's object changes.
        self.neighbourhoods: dict[str, dict[str, Any]] = {}
        #: A focused column's lineage (#1426), as its read answered; the screen it draws.
        self.column_focus: dict[str, Any] | None = None
        #: The relationship pills its screen last drew (#1477): each its line and the
        #: statements responsible.
        self.pills: dict[str, dict[str, Any]] = {}

    def scope(self) -> tuple[list[_Mapped], list[_Mapped]]:
        """The schema's tables and keys, a focused object's context, or a column's boxes."""
        return self._schema_scope()

    def path(self) -> list[dict[str, Any]]:
        """The schema first, then the traversed objects; each step keeps what is open."""
        opened = list(self.map.listed("opened"))
        # A code object's map (#1638) reads no schema, so its path starts at its object.
        steps = [{"value": "schema", "label": self.subject["schema"],
                  "focus": {"opened": opened}}] if self.database is not None else []
        steps.extend({**step, "focus": {**step["focus"], "opened": list(opened)}}
                     for step in self.context_path)
        return steps

    def focus(self, focus: dict[str, Any]) -> None:
        """The overview, an object's focused context or a column's lineage, with what
        is open and hidden on it.

        Raises:
            ConfigError: When the screen names nothing this map holds.
            AppError: When the object or column named is not one the schema or the
                index identifies.
        """
        # Opened: a table by name, or a table or view on the focused screen
        # by its node (#1426). Checked once the screen is known, below.
        opened = [str(name) for name in focus.get("opened") or []]
        lineage = str(focus.get("lineage") or self.screen.get("lineage") or _COLUMN_FLOW)
        if lineage not in _LINEAGE_LEVELS:
            raise ConfigError(f"The map has no lineage level {lineage!r}.")
        table = str(focus.get("table") or "")
        node = str(focus.get("node") or "")
        column = str(focus.get("column") or "")
        object_focus = focus.get("object")
        # The display options (#1426 Map Options): which generations and object
        # types are hidden. They filter what this map holds; they never read it.
        hidden_generations = sorted({int(one) for one in focus.get("hidden_generations") or []})
        if set(hidden_generations) - _GENERATIONS:
            raise ConfigError(f"The map has no generation {hidden_generations}.")
        hidden_types = sorted({str(one) for one in focus.get("hidden_object_types") or []})
        if set(hidden_types) - _OBJECT_TYPES:
            raise ConfigError(f"The map has no object type {hidden_types}.")
        if isinstance(object_focus, dict):
            object_focus = {"name": str(object_focus.get("name") or ""),
                            "object_type": str(object_focus.get("object_type") or ""),
                            "signature": str(object_focus.get("signature") or "")}
        # The same object focused again -- a display option changed -- keeps the
        # context this map already read for it.
        same_object = (not column and self.table_context is not None
                       and table == str(self.screen.get("table") or "")
                       and node == str(self.screen.get("node") or "")
                       and object_focus == self.screen.get("object"))
        # A map about a new object shows its first order (#1462): its second order
        # starts hidden, there to be shown by its toggle, unless the focus says
        # otherwise. A display option changed on the same object never re-hides it.
        if (not same_object and not column and "hidden_generations" not in focus
                and (table or node or object_focus is not None)):
            hidden_generations = [2]
        step = None
        if column:
            # A lineage member's own lineage (#1426), to the map's depth: any member
            # the map reads lineage for -- a routine's parameter row too (#1479).
            context = self._read_column_focus(column, kinds=self.LINEAGE_MEMBERS)
            step = {"value": column, "label": context["label"], "focus": {"column": column}}
        elif object_focus is not None:
            if not isinstance(object_focus, dict):
                raise ConfigError("A database-object focus must be an identity.")
            kind = object_focus["object_type"]
            held = self.database
            entries = {"view": held.views, "function": held.functions,
                       "procedure": held.procedures}.get(kind, ())
            matches = [entry for entry in entries
                       if entry.identity.name == object_focus["name"]
                       and str(getattr(entry.identity, "signature", "") or "") == object_focus["signature"]]
            if len(matches) != 1:
                raise AppError("This schema does not hold exactly one matching view or routine.")
            context = self.table_context if same_object else self._read_table_context(
                object_focus["name"], object_type=kind, signature=object_focus["signature"])
            # Its displayed name is its identity's name -- the name it matched by.
            step = {"value": context["root_id"], "label": matches[0].identity.name,
                    "focus": {"object": object_focus}}
        elif table:
            if table not in self._table_names():
                raise AppError(f"This schema holds no table {table!r}.")
            context = self.table_context if same_object else self._read_table_context(table)
            step = {"value": f"table:{table}", "label": table, "focus": {"table": table}}
        elif node:
            known = next((n for n, _ in self._schema_scope()[0] if n["id"] == node), None)
            previous = next((s for s in self.context_path if s["value"] == node), None)
            # A code object's map (#1638) holds what its context read identifies: the read
            # refuses a node the index does not identify as exactly one object.
            if known is None and previous is None and self.database is not None:
                raise AppError(f"This map holds no indexed node {node!r}.")
            label = (known or previous or {}).get("label", node)
            if same_object:
                context = self.table_context
            elif node.startswith(_EXTERNAL):
                target = next((key for t in self.database.tables for key in t.foreign_keys
                               if f"{_EXTERNAL}{key.referenced_schema}.{key.referenced_table}" == node),
                              None)
                if target is None:
                    raise AppError(f"This map holds no external table {node!r}.")
                context = self._read_table_context(target.referenced_table,
                                                   schema=target.referenced_schema, alias=node)
            else:
                context = self._read_table_context(node=node)
            if known is None and previous is None:
                # Opened by its identity (#1638): labelled as its context read states it.
                label = next((n.get("label") for n in context["nodes"] if n["id"] == node), node)
            step = {"value": node, "label": label, "focus": {"node": node}}
        names = self._table_names()
        openable = set(names) | {f"{_TABLE}{name}" for name in names}
        # A table of another schema a foreign key reaches, held as any table (#1668, #1707):
        # on the overview it opens, its lines hide and its neighbours show as the schema's
        # own tables do.
        schema = self.subject.get("schema")
        external = ({f"{_EXTERNAL}{key.referenced_schema}.{key.referenced_table}"
                     for one in self._tables() for key in one.foreign_keys
                     if key.referenced_schema != schema or key.referenced_table not in names}
                    if step is None else set())
        external = {one for one in external if self.map.holds_object(one)}
        openable |= external
        if step is not None and not column:
            openable |= {n["id"] for n in context["nodes"] if self._opens(n)}
        unknown = sorted(set(opened) - openable)
        if unknown:
            raise ConfigError(f"This schema holds no table or view {unknown}.")
        # Objects whose column or header lines are hidden (#1426): objects on
        # this screen.
        drawn = {f"{_TABLE}{name}" for name in names} | external | (
            {n["id"] for n in context["nodes"]} if step is not None and not column else set())
        hidden_lines: dict[str, list[str]] = {}
        for key in [key for _, key in _HIDDEN_LINES] + ["shown_neighbours"]:
            hidden = [str(one) for one in focus.get(key) or []]
            undrawn = set(hidden) - drawn
            # A pressed circle on an object's screen (#1561, #1571): an object or a
            # method it draws, with what the circles pressed before it brought.
            if key == "shown_neighbours" and step is not None and not column:
                undrawn = set()
            if undrawn:
                raise ConfigError(f"This screen draws no object {sorted(undrawn)}.")
            if hidden:
                hidden_lines[key] = hidden
        neighbourhoods = (self._pressed_generations(
            context, hidden_lines.get("shown_neighbours", []),
            self.neighbourhoods if same_object else {})
            if step is not None and not column else {})
        if step is not None:
            # Keep only the visited path, not another object or transport registry.
            at = next((i for i, s in enumerate(self.context_path)
                       if s["value"] == step["value"]), len(self.context_path))
            self.context_path = self.context_path[:at] + [step]
            if column:
                self.column_focus = context
                for box in self.focus_boxes():
                    self.map.hold_node(box)
            else:
                self.table_context = context
        else:
            self.context_path = []
        self.neighbourhoods = neighbourhoods
        self.screen = {**({"table": table} if table else {}),
                       **({"node": node} if node else {}),
                       **({"column": column} if column else {}),
                       **({"object": object_focus} if object_focus is not None else {}),
                       **({"lineage": lineage} if lineage != _COLUMN_FLOW else {}),
                       **({"hidden_generations": hidden_generations} if hidden_generations else {}),
                       **({"hidden_object_types": hidden_types} if hidden_types else {})}
        # What is open and what is hidden is the objects' state, in the Map's order (#1488 D).
        self.map.hold_lists({"opened": opened, **hidden_lines})
        self.edge_inspection = None

    def open(self, node_id: str) -> dict[str, Any] | None:
        """A Python member opens at its definition; a column, transform or line is
        selected; an object opens its database or source-file subject.

        Raises:
            ConfigError: When the node is none it holds.
            AppError: When the node carries no opening identity, or a child object
                has no unambiguous parent table.
        """
        member = self._python_member(node_id)
        if member is not None:
            return self._python_opening(member)
        if self._selects_only(node_id):
            # A column, transform or derivation (#1426) opens nothing: it is selected.
            self.map.click(node_id)
            return None
        if not self.holds(node_id):
            raise ConfigError(f"The map has no node {node_id!r}.")
        element, entry = next((n, row) for n, row in self._schema_scope()[0] if n["id"] == node_id)
        identity = dict(element.get("identity") or (entry.identity.to_dict() if entry else {}))
        if element["kind"] == "external":
            key = next(k for t in self._tables() for k in t.foreign_keys
                       if f"{_EXTERNAL}{k.referenced_schema}.{k.referenced_table}" == node_id)
            identity = {"schema": key.referenced_schema, "name": key.referenced_table,
                        "object_type": "table"}
        if not identity:
            raise AppError("This map node carries no declared opening identity.")
        if self._is_code(element):
            # Application code opens at its definition (#1464): its canonical
            # location (#1489).
            location = self.map.object_named(node_id).location
            return self._python_opening({"repository_key": location.repository_key,
                                             "relative_path": location.relative_path,
                                             "start_line": location.start_line})
        kind = str(identity.get("object_type") or element["kind"])
        owner = DatabaseObjectListing.object_type(f"{kind}s")
        parent: dict[str, Any] = {}
        if owner.IDENTITY is DatabaseChildIdentity:
            if identity.get("table"):
                parent = {"schema": identity["schema"], "table": identity["table"]}
            elif kind == "trigger":
                # The index already declares the trigger's owning table by
                # its 'trigger' relation. Use that fact, never the focus or
                # a name parsed out of a node key/definition.
                nodes, edges = self._schema_scope()
                targets = {edge["target"] for edge, _ in edges
                           if edge["source"] == node_id and edge["kind"] == "trigger"}
                tables = [dict(node.get("identity") or (row or {}).get("identity") or {})
                          for node, row in nodes if node["id"] in targets]
                if len(tables) == 1 and tables[0].get("object_type") == "table":
                    parent = {"schema": tables[0]["schema"], "table": tables[0]["name"]}
            if not parent:
                raise AppError("This map object has no unambiguous declared parent table.")
        if not self.subject.get("connection"):
            # A code object's map names no database connection (#1638): a database
            # object it reaches is drilled into here, never opened on a connection.
            raise AppError("This map names no database connection to open a database object on.")
        return {"identity": {"kind": "database_object", "subject_kind": owner.KIND,
                             "connection": self.subject["connection"], "catalog": self.subject["catalog"],
                             "schema": identity["schema"], "name": identity["name"],
                             **parent,
                             **({"signature": identity.get("signature", "")}
                                if kind in ("function", "procedure") else {})}}

    def double_click(self, node_id: str) -> None:
        """A column row focuses its lineage; a column, transform or line is selected;
        any other node it holds is drilled into."""
        if node_id in self.column_rows:
            # A column row (#1426): the map focuses on that column's lineage.
            names = set(self._table_names())
            self.map.focus(column=node_id, opened=[
                one for one in self.map.listed("opened") if one in names])
            # A drill clears the selection, as an object's does (#1466): the new screen
            # is marked only once something on it is selected.
            self.map.click(None)
            return
        if self._selects_only(node_id):
            self.map.click(node_id)
            return
        super().double_click(node_id)

    def explain(self, node_id: str) -> dict[str, Any] | None:
        """A drawn column row, Python member row or column transform, selected and
        named as a member of this map with its member context (#1399, #1426, #1464);
        any other drawn object -- a box, a line, a relationship pill -- as every
        reading names it (#1836)."""
        if node_id in self.column_rows:
            self.map.click(node_id)
            return {"member": node_id, **self._member_identity(node_id)}
        # A Python class's member row (#1464) is a member too: explained as itself.
        python_member = self._python_member(node_id)
        if python_member is not None:
            self.map.click(node_id)
            return {"member": node_id, **python_member}
        # A column transform carries its expression; a relationship pill, also drawn as a
        # transform, stands for its relationship and is named as every reading names it.
        transform = next((node for node in self.map.projection()["nodes"]
                          if node["id"] == node_id and node.get("kind") == "transform"
                          and not node.get("relationship")), None)
        if transform is None:
            return super().explain(node_id)
        self.map.click(node_id)
        return {"member": node_id, "member_kind": "transform",
                "label": transform.get("label"), "expression": transform.get("expression")}

    def selected_member(self) -> dict[str, Any] | None:
        """The Python member row the map's selection is (#1464), as an explain names it."""
        return self._python_member(self.map.selected or "")

    def _python_member(self, node_id: str) -> dict[str, Any] | None:
        """A drawn Python member row's identity (#1464, #1489): the row the context read
        chose to draw, resolved to its class's retained object and that object's
        canonical owned member -- its kind, qualified name and dotted identity, and its
        class's file with the member's own line. None when the node is no drawn member row.

        Raises:
            AppError: When the drawn row's class is no published class owning it.
        """
        if node_id not in self.lineage_ids or self.table_context is None:
            return None
        holder, drawn = next(((node, one) for node in self._drawn_context(
                                  self.table_context, self.neighbourhoods)["nodes"]
                              if self._is_code(node) for one in node.get("members") or []
                              if one["id"] == node_id), (None, None))
        if holder is None:
            return None
        owner = self.map.object_named(holder["id"])
        # The member's id as the context read publishes it (#1482 C1), never read out
        # of the drawn row's id.
        if drawn.get("code_symbol_id") is None:
            raise AppError(f"The context read states no code_symbol_id for member {node_id!r}.")
        symbol = int(drawn["code_symbol_id"])
        # The object's own published contract (#1551): one that opens to show members (a
        # class) answers which of its published members the row is; a standalone function
        # shows none.
        member = (next((one for one in owner.members if one.code_symbol_id == symbol), None)
                  if owner.opens else None)
        if member is None:
            raise AppError(f"The index publishes no class owning member {node_id!r}.")
        return {"object_type": member.symbol_kind, "name": member.qualified_name,
                "dotted_identity": owner.member_dotted_identity(member),
                "repository_key": owner.location.repository_key,
                "relative_path": owner.location.relative_path,
                "start_line": member.start_line}

    def _python_opening(self, identity: dict[str, Any]) -> dict[str, Any]:
        """A Python object's or member's opening (#1464): its file, at its definition
        line where the read states one -- the map's file's own opening (#1493)."""
        held = self.map.hold_file(
            MapFile(f"{identity['repository_key']}/{identity['relative_path']}"))
        return held.opening(identity.get("start_line"))

    def _tables(self) -> tuple[Any, ...]:
        """The schema's tables; none for a map opened on a code object by its identity
        (#1638), which reads no database schema."""
        return tuple(self.database.tables) if self.database is not None else ()

    def _table_names(self) -> list[str]:
        return [table.identity.name for table in self._tables()]

    def holds(self, node_id: str) -> bool:
        """Whether this schema holds the table, or references the external table, a node names."""
        if self.screen.get("column") and self.column_focus:
            return any(box["id"] == node_id for box in self.focus_boxes())
        if any(self.screen.get(key) for key in ("table", "node", "object")) \
                and self.table_context:
            return any(node["id"] == node_id for node in
                       self._drawn_context(self.table_context, self.neighbourhoods)["nodes"])
        if node_id.startswith(_TABLE):
            return node_id[len(_TABLE):] in self._table_names()
        if node_id.startswith(_EXTERNAL):
            return any(f"{_EXTERNAL}{key.referenced_schema}.{key.referenced_table}" == node_id
                       for table in self._tables() for key in table.foreign_keys)
        return False

    def drill(self, node_id: str) -> None:
        """Focus this object's indexed neighbourhood using the existing context read."""
        target = {"table": node_id[len(_TABLE):]} if node_id.startswith(_TABLE) else {"node": node_id}
        # Tables stay open by name; a node opened on the screen left behind does not
        # follow to the next one (#1426).
        names = set(self._table_names())
        self.map.focus(**target, opened=[one for one in self.map.listed("opened")
                                         if one in names])

    def _read_table_context(self, table: str | None = None, *, node: str | None = None,
                            schema: str | None = None, alias: str | None = None,
                            object_type: str = "table", signature: str = "") -> dict[str, Any]:
        """The existing index's bounded graph, on the host's shared index connection."""
        if self.control is None or not self.index_installation:
            raise AppError("This map has no configured index connection/installation for table context.")
        # A code object opened by its identity (#1638) names no catalog or schema: the
        # read then draws every database object an indexed relationship reaches.
        rows = list(self.control.object_map_table_context(
            self.subject.get("catalog"), self.database_provider,
            schema or self.subject.get("schema"),
            table, node, self.index_installation, object_type, signature))
        if len(rows) != 1 or rows[0]["root_count"] != 1:
            raise AppError("The index does not identify exactly one table/object for this context.")
        read = dict(rows[0])
        root = read["root_id"]
        root_id = alias or node or (f"{_TABLE}{table}" if object_type == "table" else root)
        nodes = [dict(node) for node in read.get("nodes") or []]
        for node in nodes:
            if node["id"] == root:
                node.update(id=root_id)
                if table is not None and alias is None and object_type == "table":
                    node["table"] = table
        # The one construction every reading uses (#1633); the root keeps its read id too.
        self._hold_context(nodes, list(read.get("edges") or []), {root_id: (root,)})
        edges = [{**edge,
                  "source": root_id if edge["source"] == root else edge["source"],
                  "target": root_id if edge["target"] == root else edge["target"]}
                 for edge in read.get("edges") or []]
        # The root's read id too (#1571): another read names it so.
        return {"root_id": root_id, "read_root": root, "nodes": nodes, "edges": edges}

    def _first_generation(self, context: dict[str, Any], pressed: str,
                          nodes: list[dict[str, Any]]) -> dict[str, Any]:
        """A pressed circle's first generation (#1571): its object's relations, all of
        them, one generation -- the existing context read rooted at its object (a
        method's at its class), its lines that end at the pressed object or method and
        the objects at their other ends. The screen's own object needs no read: its
        context is its first generation. ``nodes`` are the objects the screen draws."""
        owner = next((node["id"] for node in nodes for one in node.get("members") or []
                      if one["id"] == pressed), pressed)
        if owner == context["root_id"]:
            return {"nodes": [], "edges": []}
        read = self._read_table_context(node=owner)
        # The screen's object as the screen names it.
        names = {context["read_root"]: context["root_id"]}
        lines = [{**edge, "source": names.get(edge["source"], edge["source"]),
                  "target": names.get(edge["target"], edge["target"])}
                 for edge in read["edges"]
                 if (pressed in (edge.get("from_member"), edge.get("to_member"))
                     if pressed != owner else owner in (edge["source"], edge["target"]))]
        ends = {end for edge in lines for end in (edge["source"], edge["target"])} | {owner}
        # Its generation is the pressed object's, not the screen's: none of its own.
        reached = [{**{key: value for key, value in node.items() if key != "depth"},
                    "id": names.get(node["id"], node["id"])}
                   for node in read["nodes"] if names.get(node["id"], node["id"]) in ends]
        return {"nodes": reached, "edges": lines}

    def _drawn_context(self, context: dict[str, Any],
                       neighbourhoods: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """The screen's context with each pressed circle's first generation (#1571): an
        object or line read twice is drawn once, as the screen's read states it; an
        object's members are every member either read lists for it."""
        nodes = {node["id"]: dict(node) for node in context["nodes"]}
        edges = {edge["id"]: edge for edge in context["edges"]}
        for read in neighbourhoods.values():
            for node in read["nodes"]:
                held = nodes.setdefault(node["id"], dict(node))
                listed = {one["id"] for one in held.get("members") or []}
                added = [one for one in node.get("members") or [] if one["id"] not in listed]
                if added:
                    held["members"] = [*(held.get("members") or []), *added]
            for edge in read["edges"]:
                edges.setdefault(edge["id"], edge)
        return {**context, "nodes": list(nodes.values()), "edges": list(edges.values())}

    def _pressed_generations(self, context: dict[str, Any], pressed: list[str],
                             known: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """The first generation of each of the ``pressed`` circles, in their order (#1571):
        the one already read (``known``), else read now -- each pressed by an object or
        method its screen draws, with the circles pressed before it.

        Raises:
            ConfigError: When a circle names nothing the screen draws.
        """
        neighbourhoods: dict[str, dict[str, Any]] = {}
        for name in pressed:
            drawn = self._drawn_context(context, neighbourhoods)["nodes"]
            names = {node["id"] for node in drawn} | {
                one["id"] for node in drawn for one in node.get("members") or []
                if self.map.holds_object(one["id"])}
            if name not in names:
                raise ConfigError(f"This screen draws no object {[name]}.")
            neighbourhoods[name] = known.get(name) or self._first_generation(context, name, drawn)
        return neighbourhoods

    def _schema_scope(self) -> tuple[list[_Mapped], list[_Mapped]]:
        """The schema's tables, the external tables its foreign keys reach, and those keys.

        A foreign key to a table outside this schema is related to that table as
        an external element. Each table and key is beside the row it maps.
        On a column's focused lineage (#1426) the elements are its objects' boxes.
        """
        if self.screen.get("column") and self.column_focus:
            return [(box, None) for box in self.focus_boxes()], []
        held = self.database
        if any(self.screen.get(key) for key in ("table", "node", "object")) \
                and self.table_context:
            # With each pressed circle's first generation (#1571).
            drawn = self._drawn_context(self.table_context, self.neighbourhoods)
            return ([(dict(n), held.table(str(n.get("table", ""))) if held is not None else None)
                     for n in drawn["nodes"]],
                    [(dict(e), None) for e in drawn["edges"]])
        if held is None:
            # A code object's map (#1638) has no schema overview: only its object's context.
            return [], []
        schema = self.subject["schema"]
        here = set(self._table_names())
        elements: dict[str, _Mapped] = {}
        for table in held.tables:
            name = table.identity.name
            elements[f"{_TABLE}{name}"] = ({"id": f"{_TABLE}{name}", "kind": "table",
                                            "table": name, "label": name}, table)
        relations: list[_Mapped] = []
        for table in held.tables:
            name = table.identity.name
            for index, key in enumerate(table.foreign_keys):
                inside = key.referenced_schema == schema and key.referenced_table in here
                target = (f"{_TABLE}{key.referenced_table}" if inside else
                          f"{_EXTERNAL}{key.referenced_schema}.{key.referenced_table}")
                if not inside and target not in elements:
                    # A table of another schema is as much a table of the estate (#1668):
                    # held from its own schema's live listing -- read once per schema,
                    # through the canonical DatabaseSchema read -- so it opens, and its
                    # controls act on it, as any table's do. A map with no live connection
                    # has no listing to read it from.
                    if self.map.lists_schemas:
                        self.map.hold_node({"id": target, "identity": {
                            "schema": key.referenced_schema, "name": key.referenced_table,
                            "object_type": "table"}})
                    elements[target] = ({"id": target, "kind": "external",
                                         "label": f"{key.referenced_schema}.{key.referenced_table}"},
                                        None)
                self.map.hold_relationship(ForeignKey(key))
                # Its column pairs are the map's relationships as the key is (#1716): held
                # by the reading; the presentation draws those an expanded end shows.
                for pair in ForeignKeyColumn.pairs(key):
                    self.map.hold_relationship(pair)
                relations.append(({
                    "id": f"fk:{name}:{key.name}:{index}", "kind": "foreign_key",
                    "source": f"{_TABLE}{name}", "target": target,
                }, key))
        return list(elements.values()), relations

    def project(self) -> dict[str, Any]:
        """The schema's tables and their foreign keys; opened tables show their columns.

        A foreign key to a table outside this schema is drawn to that table as
        an external node.
        """
        self.column_rows = set()
        if self.screen.get("column") and self.column_focus:
            return self._column_focus_projection()
        # Each pressed circle's first generation, read once when pressed (#1571); a
        # released one's dropped.
        if any(self.screen.get(key) for key in ("table", "node", "object")) and self.table_context:
            self.neighbourhoods = self._pressed_generations(
                self.table_context, [str(one) for one in self.map.listed("shown_neighbours")],
                self.neighbourhoods)
        opened = self.map.flagged("opened")
        elements, relations = self._schema_scope()
        # Where the index can be read (#1426), every table and view is an ER box
        # with a +/- header; an expanded one shows its columns as rows, and
        # #1425's derivations attach to rows or boxes as each end is expanded.
        openable = ([element for element, _ in elements if self._opens(element)]
                    if self.control is not None else [])
        # Functions and procedures are the same panel (#1426 design): each opens
        # like a view, to its parameters -- IN, OUT and INOUT (#1440).
        panels = ([element for element, _ in elements if self._is_panel(element)]
                  if self.control is not None else [])
        # The column lineage is the database objects' (#1461): a Python class's rows
        # are its members, as the context read lists them.
        with_lineage = any(not self._is_code(element) for element in openable)
        nodes = []
        for element, table in elements:
            if table is None:
                nodes.append(element)
                continue
            nodes.append({**element, "columns": MapPresentation.table_rows(
                table.columns, table.column_keys()["primary_key"])
                if element.get("table") in opened and not with_lineage else []})
        edges = [{**relation, **({name: value for name, value
                                  in self.map.hold_relationship(ForeignKey(key)).details().items()
                                  if name != "constraint"} if key else {})}
                 for relation, key in relations]
        # A call between two methods of one class (#1561) is drawn only while one of
        # its two methods shows its immediate relations.
        neighbours = self.map.flagged("shown_neighbours")
        edges = [edge for edge in edges
                 if edge["source"] != edge["target"] or not edge.get("from_member")
                 or not edge.get("to_member")
                 or {edge["from_member"], edge["to_member"]} & neighbours]
        self.lineage_ids = set()
        presentation = MapPresentation(self.map, self.map.current_focus)
        toggles: dict[str, Any] = {}
        expanded = {element["id"] for element in openable
                    if element["id"] in opened or element.get("table") in opened}
        code = {node["id"] for node in nodes if self._is_code(node)}
        presentation.er_headers(nodes, openable, expanded, panels,
                                {element["id"]: self._lineage_identity(element)
                                 for element in openable + panels if element["id"] not in code},
                                code, {kind: self.map.flagged(state)
                                       for kind, state in self.CONTROL_STATES.items()})
        presentation.member_rows(nodes, edges, expanded, code, neighbours, {
            one["id"] for node in nodes if node["id"] in code
            for one in node.get("members") or [] if self.map.holds_object(one["id"])})
        database = [element for element in openable if not self._is_code(element)]
        expanded_database = expanded & {element["id"] for element in database}
        # Whether the map is focused on one object: its generations can then be hidden.
        focused = (not self.screen.get("column") and self.table_context is not None
                   and any(self.screen.get(key) for key in ("table", "node", "object")))
        if with_lineage:
            detail = self.screen.get("lineage") == _DERIVATION_DETAIL
            toggles = {"toggles": [presentation.lineage_toggle(detail, {
                **self.map.current_focus,
                "lineage": _COLUMN_FLOW if detail else _DERIVATION_DETAIL})]}
            if expanded_database:
                lineage = self._column_lineage(presentation, nodes, edges, database,
                                               expanded_database, detail)
                if lineage is not None:
                    presentation.relationship_pills(nodes, edges)
                    self._retain(presentation)
                    shown = self._shown_objects(presentation, nodes, edges, expanded)
                    return {"nodes": nodes, "edges": edges, "path": self.path(),
                            **self._center(), **toggles, **presentation.view_actions(
                                [one for one in openable if one["id"] in shown],
                                [one for one in panels if one["id"] in shown], focused,
                                self._listed(openable)),
                            **lineage}
        presentation.relationship_pills(nodes, edges)
        self._retain(presentation)
        details = presentation.pill_details(nodes)
        selected_edge = next(((edge, key) for edge, key in relations
                              if edge["id"] == self.map.selected), None)
        if selected_edge is not None:
            edge, key = selected_edge
            facts = (self.map.hold_relationship(ForeignKey(key)).details()
                     if key and edge["kind"] == "foreign_key" else None)
            details = presentation.relationship_details(edge, facts, nodes)
        shown = self._shown_objects(presentation, nodes, edges, expanded)
        actions = presentation.view_actions([one for one in openable if one["id"] in shown],
                                            [one for one in panels if one["id"] in shown],
                                            focused, self._listed(openable))
        return {"nodes": nodes, "edges": edges, "path": self.path(), "details": details,
                **self._center(), **toggles, **actions,
                "selected": self._highlighted(presentation, nodes, edges)}

    # -- what the schema reading presents, and how its lineage is read ---------------

    def opened_name(self, element_id: str) -> str:
        """The name an element is listed by in the opened list (#1552)."""
        return self._listed_name(next(n for n, _ in self.scope()[0] if n["id"] == element_id))

    @staticmethod
    def _listed_name(element: dict[str, Any]) -> str:
        """An element's opened-list name: a table of the schema by its name, any other
        object by its drawn id."""
        return str(element.get("table") or element["id"])

    def _listed(self, openable: list[dict[str, Any]]) -> dict[str, str]:
        """Each openable object's opened-list name."""
        return {element["id"]: self._listed_name(element) for element in openable}

    def _opens(self, element: dict[str, Any]) -> bool:
        """Whether a drawn object opens to show its rows (#1426, #1494): its held mapped
        object's own answer; a node naming no held object (an external table) does not."""
        return self.map.holds_object(element["id"]) and self.map.object_named(element["id"]).opens

    def _is_panel(self, element: dict[str, Any]) -> bool:
        """Whether a drawn object is a panel with no rows to open (#1426): a held object --
        a code function, a trigger -- that does not open, by its own answer."""
        return (self.map.holds_object(element["id"])
                and not self.map.object_named(element["id"]).opens)

    def _lineage_identity(self, element: dict[str, Any]) -> tuple[str, str, str]:
        """How the lineage reads name a drawn object: its held mapped object's own
        lineage identity (#1494 C-2)."""
        return self.map.object_named(element["id"]).lineage_identity

    def _known_column(self, owner: Any, node: str, name: str) -> dict[str, Any]:
        """A drawn column's type and keys, each from its canonical owner (#1494 C-1): a
        live table's or view's catalog column, a table's own keys; a routine's
        parameter row and an index-only object's row their published member's type,
        with no keys -- none is imposed on them."""
        # What the owner contains is its own declaration (DatabaseObject.MEMBERS); keys
        # are a table's (column_keys). An index-only owner states neither: its rows are
        # its retained members' (#1551 #2).
        catalog = owner.column(name) if getattr(owner, "MEMBERS", None) == "columns" else None
        member = self.map.member(node)
        return {"data_type": (catalog.type if catalog is not None
                              else member.data_type if member is not None else ""),
                "keys": owner.column_keys() if hasattr(owner, "column_keys") else None}

    def _column_lineage(self, presentation: MapPresentation, nodes: list[dict[str, Any]],
                        edges: list[dict[str, Any]], openable: list[dict[str, Any]],
                        expanded: set[str], detail: bool) -> dict[str, Any] | None:
        """The opened objects' column lineage (#1426): read once per projection through
        the governed read, each column resolved through its owners, drawn by
        presentation; where the selection is one of its rows, transforms or lines, its
        upstream and downstream marked and described. None otherwise."""
        identities = {element["id"]: self._lineage_identity(element) for element in openable}
        read = self.read_column_lineage(list(identities.values()))
        owner_of = {identity: element_id for element_id, identity in identities.items()}
        # Each opened object is its held mapped object: the owner of its columns' facts.
        held = {element["id"]: self.map.object_named(element["id"]) for element in openable}
        # The foreign keys are their tables' own (DatabaseTable.foreign_keys).
        rows = {element_id: one for element_id, one in held.items()
                if hasattr(one, "foreign_keys")}
        # Each of their keys' column pairs, the one the map holds (#1716) -- a table of
        # another schema's held here too: by key, in its order, as presentation draws them.
        pairs = {(element_id, index): tuple(self.map.hold_relationship(one)
                                            for one in ForeignKeyColumn.pairs(key))
                 for element_id, row in rows.items() if row is not None
                 for index, key in enumerate(row.foreign_keys)}
        known = {column["id"]: self._known_column(held[owner], column["id"], column["column"])
                 for column in read.get("columns") or []
                 if (owner := owner_of.get((column["schema"], column["name"],
                                            column["object_type"]))) is not None}
        # Database objects only: a Python class or function (#1461) has no schema identity.
        owners = {self._lineage_identity(node): node["id"] for node in nodes
                  if (node.get("identity") or {}).get("object_type") and not self._is_code(node)}
        routines = {owner for owner in identities if self.map.object_named(owner).is_routine}
        external = {(key.referenced_schema, key.referenced_table): drawn
                    for row in rows.values() if row is not None for key in row.foreign_keys
                    if any(edge["target"] == (drawn := f"{_EXTERNAL}{key.referenced_schema}."
                                                       f"{key.referenced_table}")
                           for edge in edges)}
        drawn = presentation.column_lineage(nodes, edges, expanded, identities, read, known,
                                            detail, owners, routines, external,
                                            self.derivation_paths, rows, pairs)
        self._retain(presentation)
        selected = self.map.selected
        if selected not in self.lineage_ids:
            return None
        upstream = {one["id"] for one in read.get("upstream") or []}
        downstream = {one["id"] for one in read.get("downstream") or []}
        presentation.render_marks(nodes, edges, *self._lineage_marks(
            nodes, edges, upstream, downstream, drawn["display"], presentation.graph(nodes),
            self._key_relations(edges, drawn["display"])))
        return {"details": presentation.lineage_details(read, drawn),
                "marked": True, "selected": selected}

    def _key_relations(self, edges: list[dict[str, Any]], display: dict[str, str],
                       ) -> tuple[set[str], set[str]]:
        """A selected column's foreign keys (#1678), as the map object model relates them:
        the drawn lines of the column pairs its MapColumn is an end of -- incoming and
        outgoing -- and the rows (or collapsed boxes) at their other ends. None for any
        other selection. Foreign keys, never lineage: the lineage is the read's."""
        selected = self.map.selected
        if selected is None or not self.map.holds_object(selected):
            return set(), set()
        pairs = {one.identity for one in self.map.relationships_of(
            self.map.object_named(selected), ForeignKeyColumn.KIND)}
        lines = {edge["id"] for edge in edges if self.lines.get(edge["id"]) in pairs}
        ends = {display.get(end, end) for edge in edges if edge["id"] in lines
                for end in (edge.get("from", edge["source"]), edge.get("to", edge["target"]))}
        return ends - {selected}, lines

    @staticmethod
    def _line_columns(columns: set[str], edge: dict[str, Any] | None,
                      display: dict[str, str]) -> set[str]:
        """The drawn column rows a selected line joins (#1426): they read as selected
        columns. An end in a collapsed object, or a line naming no column, gives none."""
        if edge is None:
            return set()
        ends = {display.get(one, one) for one in (edge.get("from", edge["source"]),
                                                  edge.get("to", edge["target"]))}
        return ends & columns

    def _lineage_marks(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                       upstream: set[str], downstream: set[str], display: dict[str, str],
                       graph: dict[str, Any],
                       related: tuple[set[str], set[str]] = (set(), set()),
                       ) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """What a lineage selection highlights: its upstream and downstream, everything
        else subdued (#1426). A collapsed box is marked for the columns it holds; an
        edge by the underlying pair it joins; the object holding the selected column
        is ``focus``, every other object holding a marked column ``first``. A selected
        column's foreign keys (#1678, ``related``: the rows or boxes at their other ends,
        their lines) are ``first`` where the lineage marks them nothing -- a relationship,
        never lineage."""
        related_nodes, related_lines = related
        selected = self.map.selected
        chosen_edge = next((edge for edge in edges if edge["id"] == selected), None)
        if chosen_edge is not None:
            # An edge selected: what its source derives from, and what its target feeds.
            upstream = upstream | {chosen_edge.get("from", chosen_edge["source"])}
            downstream = downstream | {chosen_edge.get("to", chosen_edge["target"])}
        before = upstream | {selected}
        after = downstream | {selected}
        shown_up = {display.get(one, one) for one in upstream}
        shown_down = {display.get(one, one) for one in downstream}
        # A selected line's columns read as selected columns (#1426).
        joined = self._line_columns(graph["columns"], chosen_edge, display)
        marks: dict[str, list[str]] = {}
        lit: set[str] = set()
        for node in nodes:
            if node["id"] in graph["parts"]:
                continue
            # A display row is marked as the parameter it stands for (#1451).
            own = graph["stands"].get(node["id"], node["id"])
            mark = (["focus"] if own == selected or own in joined else
                    ["upstream"] if own in shown_up else
                    ["downstream"] if own in shown_down else
                    ["first"] if node["id"] in related_nodes else [])
            if mark:
                marks[node["id"]] = mark
                if node["id"] in graph["parents"]:
                    lit.add(graph["parents"][node["id"]])
        holder = graph["parents"].get(selected)
        for node in nodes:
            if node["id"] in lit and not marks.get(node["id"]):
                marks[node["id"]] = ["focus"] if node["id"] == holder else ["first"]
        for node in nodes:
            # An object holding a lit column is not subdued: its rows would be too.
            if (not marks.get(node["id"]) and node["id"] not in graph["parts"]
                    and node["id"] not in lit):
                marks[node["id"]] = ["subdued"]
        edge_marks = {}
        for edge in edges:
            start = edge.get("from", edge["source"])
            end = edge.get("to", edge["target"])
            edge_marks[edge["id"]] = (["focus"] if edge["id"] == selected else
                                      ["upstream"] if start in upstream and end in before else
                                      ["downstream"] if start in after and end in downstream
                                      else ["first"] if edge["id"] in related_lines
                                      else ["subdued"])
        return marks, edge_marks

    def _focus_marks(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                     selected: str | None, graph: dict[str, Any],
                     ) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """What the focused lineage highlights, as every map screen decides it (#1466):
        nothing unless selected; a selected column, transform or line its upstream and
        downstream over the lines drawn; a selected object its genealogy."""
        if selected is None or selected not in self.lineage_ids:
            _, node_marks, edge_marks = self.highlights(nodes, edges, graph)
            return node_marks, edge_marks
        feeds: dict[str, set[str]] = {}
        fed: dict[str, set[str]] = {}
        for edge in edges:
            feeds.setdefault(edge["source"], set()).add(edge["target"])
            fed.setdefault(edge["target"], set()).add(edge["source"])

        def reached(start: str, step: dict[str, set[str]]) -> set[str]:
            found: set[str] = set()
            pending = list(step.get(start, set()))
            while pending:
                one = pending.pop()
                if one not in found:
                    found.add(one)
                    pending.extend(step.get(one, set()))
            return found

        line = next((edge for edge in edges if edge["id"] == selected), None)
        upstream = reached(line["source"] if line else selected, fed)
        downstream = reached(line["target"] if line else selected, feeds)
        return self._lineage_marks(nodes, edges, upstream, downstream, {}, graph)

    def _center(self) -> dict[str, str]:
        """The map's centre (#1457): the object a focused map is about, where there is one."""
        subject = self._subject_id()
        return {"center": subject} if subject is not None else {}

    def _subject_id(self) -> str | None:
        """The drawn id of the object a map focused on one object is about (#1457):
        its table context's root -- generation 0 -- or None (an overview, a column)."""
        focused = (not self.screen.get("column") and self.table_context is not None
                   and any(self.screen.get(key) for key in ("table", "node", "object")))
        return self.table_context["root_id"] if focused else None

    def _shown_objects(self, presentation: MapPresentation, nodes: list[dict[str, Any]],
                       edges: list[dict[str, Any]], expanded: set[str]) -> set[str]:
        """Which objects the Map Options hide (#1426): those of a hidden generation -- on
        a map focused on one object -- or of a hidden type, never the focused object
        itself, never an immediate neighbour shown. Presentation takes them out with
        their rows and lines, and every hidden line. Reads nothing. Returns the ids of
        the objects still shown."""
        graph = presentation.graph(nodes)
        objects = [node for node in nodes
                   if node["id"] not in graph["parents"] and node["id"] not in graph["between"]]
        generations = set(self.screen.get("hidden_generations") or [])
        types = set(self.screen.get("hidden_object_types") or [])
        root = self._subject_id()
        neighbours = self.map.flagged("shown_neighbours")
        shown = set(neighbours)
        if neighbours:
            # An object's immediate relations, or a method's -- its own lines (#1561).
            for edge, _ in self._schema_scope()[1]:
                if edge["source"] in neighbours or edge.get("from_member") in neighbours:
                    shown.add(edge["target"])
                if edge["target"] in neighbours or edge.get("to_member") in neighbours:
                    shown.add(edge["source"])
        hidden = set() if self.screen.get("column") else {
            node["id"] for node in objects if node["id"] != root and (
                (root is not None and node.get("depth") in generations and node["id"] not in shown)
                or self._of_types(node, types))}
        # The objects of a hidden generation shown only for a pressed circle (#1561):
        # first order only -- none of their other lines is shown.
        revealed = set() if self.screen.get("column") or root is None else {
            node["id"] for node in objects if node["id"] != root
            and node.get("depth") in generations and node["id"] not in hidden}
        presentation.drop_objects(nodes, edges, hidden)
        presentation.drop_unrevealed_lines(nodes, edges, revealed, neighbours)
        presentation.drop_hidden_lines(nodes, edges, self.map.flagged("hidden_connections"),
                                       self.map.flagged("hidden_relationships"))
        # Repeated lines between two boxes, one of them collapsed, one line (#1719); what
        # it drew kept for the gestures that follow.
        presentation.consolidate_lines(nodes, edges, expanded)
        self._retain(presentation)
        # A member shown for its lines goes once none of them is drawn (#1560).
        self.lineage_ids -= presentation.drop_unconnected_members(nodes, edges)
        return {node["id"] for node in objects if node["id"] not in hidden}

    def focus_boxes(self) -> list[dict[str, Any]]:
        """The objects holding the focused lineage's rows, one ER box each: its columns
        and its routines' parameter rows -- the lineage members that are not transforms
        (#1479)."""
        boxes: dict[str, dict[str, Any]] = {}
        for one in (self.column_focus or {}).get("nodes") or []:
            if (one["member_kind"] not in self.LINEAGE_MEMBERS
                    or one["member_kind"] == "transform" or one["object_id"] in boxes):
                continue
            boxes[one["object_id"]] = {
                "id": one["object_id"],
                # The panel the read states (#1476): a temporary table is a table.
                "kind": one["kind"],
                "label": f"{one['schema']}.{one['object']}",
                "identity": {"schema": one["schema"], "name": one["object"],
                             "object_type": one["object_type"],
                             "signature": one.get("signature") or ""}}
        return list(boxes.values())

    # -- lineage: its governed reads and traversal (#1491, #1482 D2) --------------

    def read_column_lineage(self, identities: list[tuple[str, str, str]]) -> dict[str, Any]:
        """The opened objects' column lineage by the governed read
        (``code.f_object_map_column_lineage``), with the selected member's reach: read
        once per projection and never kept (#1426)."""
        selected = str(self.map.selected or "")
        member = (int(selected[3:]) if selected.startswith("db:") and selected[3:].isdigit()
                  else None)
        read = self.control.object_map_column_lineage(
            self.subject.get("catalog"), self.database_provider, identities, member)
        self._hold_members(read)
        return read

    def _hold_members(self, read: dict[str, Any]) -> None:
        """Each member a lineage ``read`` states, as its indexed object's published member,
        held by the map as the one canonical map object its node names (#1491 Q6, #1698)
        -- what the read states of it, never more."""
        # Each read names the published member_mode as it does: a column row's "mode",
        # a transform row's and a focus node's "role".
        members = [(IndexedDatabaseObject(str(one["schema"]), str(one["name"]),
                                          str(one["object_type"]),
                                          str(one.get("signature") or "")),
                    one["id"], one.get("member_kind") or "column", one["column"],
                    one.get("mode"), one)
                   for one in read.get("columns") or []]
        members += [(IndexedDatabaseObject(str(one["schema"]), str(one["name"]),
                                           str(one["object_type"]),
                                           str(one.get("signature") or "")),
                     one["id"], one.get("member_kind") or "transform",
                     one["key"], one.get("role"), one)
                    for one in read.get("transforms") or []]
        members += [(IndexedDatabaseObject(str(one["schema"]), str(one["object"]),
                                           str(one["object_type"]),
                                           str(one.get("signature") or "")),
                     one["id"], one["member_kind"], one["name"], one.get("role"), one)
                    for one in read.get("nodes") or []]
        for owner, node, kind, name, mode, one in members:
            # A column's or parameter's published node resolves first to its live map
            # object, held by its table, view or routine (#1678, #1696), which then retains
            # the published member (#1698); a member with no live one is its own
            # MapDatabaseMember.
            if kind in ("column", "parameter"):
                self.map.name_member(str(node), (owner.schema, owner.name, owner.object_type,
                                                 owner.signature), str(name))
            self.map.hold_member(owner.member(
                str(node), str(kind), str(name), data_type=str(one.get("data_type") or ""),
                ordinal=one.get("ordinal"), mode=str(mode or ""),
                expression=str(one.get("expression") or ""),
                language=str(one.get("language") or "")))

    def derivation_paths(self, read: dict[str, Any], ends: dict[str, Any],
                         columns: dict[str, Any], transforms: dict[str, Any],
                         ) -> list[tuple[tuple[str, ...], tuple[Derivation, ...]]]:
        """Each derivation path between two of ``ends`` that the lineage ``read`` states:
        from every end, its derivations followed through published intermediates to
        the first end reached (#1425); a path counts when either end is a column row. Each step is
        the map's derivation relationship (#1491), held by its identity."""
        onward: dict[str, list[Derivation]] = {}
        for edge in read.get("edges") or []:
            step = self.map.hold_relationship(Derivation.read(edge))
            onward.setdefault(step.source, []).append(step)
        paths: list[tuple[tuple[str, ...], tuple[Derivation, ...]]] = []
        emitted: set[tuple[str, ...]] = set()
        for start in ends:
            # Evidence choices belong to this walk, never to the retained relationship.
            stack = [(start, (start,), (), None, (), frozenset())]
            while stack:
                node, path, hops, previous, value_context, visited = stack.pop()
                member = self.map.member(node)
                for step in onward.get(node, ()):
                    for observation in step.evidence or (None,):
                        if (hops and member is not None
                                and member.member_kind in ("variable", "parameter")
                                and hops[-1].reference_kind == "derivation_output"
                                and step.reference_kind == "derivation_input"):
                            # The index has already decided which assignment reaches
                            # this use. Preserve that choice; do not analyse statements.
                            if previous is None or observation is None:
                                continue
                            assignment_site = self.map.member(
                                f"db:{previous.get('observed_in_node_id')}")
                            use_site = self.map.member(
                                f"db:{observation.get('observed_in_node_id')}")
                            if (assignment_site is None or use_site is None
                                    or use_site.owner != member.owner
                                    or not previous.get("observed_definition_hash")
                                    or not observation.get("observed_definition_hash")
                                    or previous.get("statement_ordinal") is None
                                    or observation.get("statement_ordinal") is None):
                                continue
                            if assignment_site.owner == member.owner:
                                if (previous["observed_definition_hash"]
                                        != observation["observed_definition_hash"]
                                        or previous["statement_ordinal"]
                                        != observation["statement_ordinal"]):
                                    continue
                            elif (member.member_kind != "parameter"
                                  or observation["statement_ordinal"] != 0):
                                # A published caller input supplies the callee's initial
                                # parameter value, not an internal callee assignment.
                                continue
                        target = step.target
                        arrival = self.map.member(target)
                        next_value = value_context
                        if (arrival is not None
                                and arrival.member_kind in ("variable", "parameter")):
                            site = (self.map.member(f"db:{observation.get('observed_in_node_id')}")
                                    if observation else None)
                            next_value = (target, site.owner if site else None,
                                          (observation.get("observed_definition_hash")
                                           if observation else None),
                                          (observation.get("statement_ordinal")
                                           if observation else None))
                        context = (target, next_value)
                        if context in visited:
                            continue
                        if target in ends:
                            identity = tuple(hop.reference_id for hop in hops + (step,))
                            if (start in columns or target in columns) and identity not in emitted:
                                emitted.add(identity)
                                paths.append((path + (target,), hops + (step,)))
                        elif target in transforms:
                            stack.append((target, path + (target,), hops + (step,),
                                          observation, next_value, visited | {context}))
        return paths

    def _read_column_focus(self, column: str, depth: int | None = COLUMN_FOCUS_DEPTH,
                           kinds: tuple[str, ...] = ("column",)) -> dict[str, Any]:
        """A member's lineage to ``depth`` -- the map's depth unless given, all of it
        for None (#1429) -- by the governed read; with its label.

        Raises:
            AppError: When the map cannot read the index, or the node is no
                indexed member of ``kinds``.
        """
        member = column[len("db:"):] if column.startswith("db:") else ""
        if self.control is None or not member.isdigit():
            raise AppError("This map can focus only an indexed column's lineage.")
        read = dict(self.control.object_map_column_focus(int(member), depth))
        start = next((one for one in read.get("nodes") or [] if one["id"] == column), None)
        if start is None or start["member_kind"] not in kinds:
            raise AppError("The index holds no column for this node.")
        read["label"] = f"{start['schema']}.{start['object']}.{start['name']}"
        self._hold_members(read)
        return read

    def column_lineage(self, limit: int | None = None) -> dict[str, Any]:
        """The selected member's full lineage (#1426, #1429), for the AI: the map's
        ``column_lineage``, answered by this reading's governed reads.

        Raises:
            AppError: When no column, transform or line of this map is selected, or
                the read refuses.
        """
        selected = str(self.map.selected or "")
        if selected.startswith("db:") and (selected in self.column_rows
                                           or selected in self.lineage_ids):
            return self._member_lineage(selected, limit)
        screen = self.map.projection() if selected else {"nodes": [], "edges": []}
        line = next((edge for edge in screen["edges"] if edge["id"] == selected), None)
        if line is None:
            raise AppError("The map has no selected column, transform or line to read the "
                           "lineage of.")
        names = {node["id"]: node.get("label") or node["id"] for node in screen["nodes"]}
        ends = [one for one in (line.get("from", line["source"]), line.get("to", line["target"]))
                if one in self.column_rows]
        # The line's facts are its relationship's (#1551 #7): the drawn line names which.
        identity = self.lines.get(line["id"], (IndexReference.KIND, line["id"]))
        held = self.map.relationship(identity)
        facts = held.details() if held is not None else {}
        flow = self.flows.get(line["id"])
        return {"line": {
                    "id": line["id"], "relationship": line["kind"],
                    "reference_kind": facts.get("reference_kind"),
                    "source": names.get(line["source"], line["source"]),
                    "target": names.get(line["target"], line["target"]),
                    "constraint": facts.get("constraint"),
                    "columns": facts.get("columns"),
                    "referenced_columns": facts.get("referenced_columns"),
                    "through": sorted(set(flow[1:-1])) if flow else None,
                    "evidence": facts.get("evidence") or []},
                "ends": [self._member_lineage(one, limit) for one in ends]}

    def _member_lineage(self, member: str, limit: int | None) -> dict[str, Any]:
        """One column's or transform's full lineage, bounded by ``limit`` (#1429)."""
        read = self._read_column_focus(member, None, self.LINEAGE_MEMBERS)
        reach = ("depth", "upstream", "downstream")
        nodes = sorted(read["nodes"], key=lambda one: (one["depth"], one["schema"],
                                                        one["object"], one["ordinal"] or 0))
        held = {one["id"]: self.map.member(one["id"]) for one in nodes}
        columns = [{"id": one["id"], "schema": held[one["id"]].owner.schema,
                    "object": held[one["id"]].owner.name,
                    "object_type": held[one["id"]].owner.object_type,
                    "column": held[one["id"]].name, "data_type": held[one["id"]].data_type,
                    **{key: one[key] for key in reach}}
                   for one in nodes if one["member_kind"] == "column"]
        transforms = [{"id": one["id"],
                       "label": MapPresentation.transform_label(held[one["id"]].mode,
                                                 held[one["id"]].expression,
                                                 held[one["id"]].name),
                       "role": held[one["id"]].mode, "expression": held[one["id"]].expression,
                       "schema": held[one["id"]].owner.schema,
                       "object": held[one["id"]].owner.name,
                       "object_type": held[one["id"]].owner.object_type,
                       **{key: one[key] for key in reach}}
                      for one in nodes if one["member_kind"] != "column"]
        steps = [{"source": edge["source"], "target": edge["target"],
                  "kind": edge["kind"], "evidence": edge.get("evidence") or []}
                 for edge in read.get("edges") or []]
        start = next(one for one in read["nodes"] if one["id"] == member)

        def bounded(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return items if limit is None else items[:limit]

        # A column keeps the identity it is answered by (#1426); any other member
        # says what it is.
        named = ({"column": {"id": member, **self._member_identity(member)}}
                 if member in self.column_rows else
                 {"member": {"id": member, "member_kind": start["member_kind"],
                             "schema": start["schema"], "object": start["object"],
                             "object_type": start["object_type"], "name": start["name"]}})
        return {**named, "depth": self.COLUMN_FOCUS_DEPTH,
                "max_depth": max((one["depth"] for one in nodes), default=0),
                "totals": {"columns": len(columns), "transforms": len(transforms),
                           "steps": len(steps)},
                "limit": limit,
                "truncated": limit is not None and any(
                    len(items) > limit for items in (columns, transforms, steps)),
                "columns": bounded(columns), "transforms": bounded(transforms),
                "steps": bounded(steps)}

    def _focus_owner(self, box: dict[str, Any]) -> Any:
        """The canonical owner of a focused-lineage box's columns: the schema's own table
        where the box is one -- the map's DatabaseSchema answers it; any other box stays the
        index's reference (#1551 #11b), its rows its retained members'."""
        identity = box["identity"]
        if (self.database is not None and identity["schema"] == self.subject.get("schema")
                and identity["object_type"] == "table"):
            return self.database.table(str(identity["name"]))
        return None

    def _member_identity(self, node: str) -> dict[str, str]:
        """A drawn column's identity as its retained member states it (#1551 #4): its
        object's schema, name and type, and its own name."""
        member = self.map.member(node)
        return {"schema": member.owner.schema, "object": member.owner.name,
                "object_type": member.owner.object_type, "column": member.name}

    def _of_types(self, node: dict[str, Any], types: set[str]) -> bool:
        """Whether a drawn object is of one of the hidden ``types`` (#1426 Map Options,
        #1551 #6): an external table -- this reading's element for a foreign key's
        referenced table -- is a table; a held database object is of the canonical type
        its published index type names, or of one that type specializes (a temporary
        table is a table); a code object, or a node naming no held object, is of none."""
        if node.get("kind") == "external":
            return "table" in types
        if not self.map.holds_object(node["id"]) or self._is_code(node):
            return False
        kind = self.map.object_named(node["id"]).lineage_identity[2]
        try:
            own = DatabaseObjectListing.object_type(f"{kind}s")
            return any(issubclass(own, DatabaseObjectListing.object_type(f"{one}s"))
                       for one in types)
        except DatabaseError:
            return kind in types

    def _column_focus_projection(self) -> dict[str, Any]:
        """A double-clicked column's lineage within the map's depth (#1426).

        The approved visual: each object holding a participating column is an
        ER box of its name and those columns only; the transforms on the paths
        between those columns are small nodes along the lines, labelled by role
        and what they apply; arrows show the flow, left to right. A transform
        on no path between two drawn columns is not drawn. Right-click (the
        details) states a transform's or line's full expression and evidence.
        Depth is the read's own. A row double-clicked here focuses that column
        in turn; the path leads back.
        """
        read = self.column_focus or {}
        boxes = self.focus_boxes()
        presentation = MapPresentation(self.map, self.map.current_focus)
        # Each row resolved through its owners: its table where the map holds it; a
        # routine's parameter row its published member (#1479), as focus_boxes holds them.
        known = {one["id"]: self._known_column(
                     self._focus_owner(next(b for b in boxes if b["id"] == one["object_id"])),
                     one["id"], one["name"])
                 for one in read.get("nodes") or []
                 if one["member_kind"] in self.LINEAGE_MEMBERS
                 and one["member_kind"] != "transform"}
        nodes, columns, transforms = presentation.focus_rows(boxes, read, known)
        # Every path between two drawn columns, its transforms shown -- but for one
        # that only carries a column forward: there the line runs column to column.
        ends = {key: key for key in columns}
        drawn = presentation.derivation_edges(
            self.derivation_paths(read, ends, columns, transforms), ends,
            {key for key in transforms
             if (self.map.member(key).member_kind != "transform"
                 or MapPresentation.transforms_anything(self.map.member(key).mode,
                                                       self.map.member(key).expression))})
        edges = [{key: value for key, value in edge.items() if key not in ("from", "to")}
                 for edge in drawn.values()]
        used = {end for edge in edges for end in (edge["source"], edge["target"])}
        nodes.extend(columns.values())
        nodes.extend(one for key, one in transforms.items() if key in used)
        self.lineage_ids = (set(columns)
                            | (set(transforms) & used) | {edge["id"] for edge in edges})
        self._retain(presentation)
        self.column_rows = set(columns)
        held = self.lineage_ids | {box["id"] for box in boxes}
        # Marked only as explicitly selected (#1466), as on every map screen; the
        # details describe the focused column until something is.
        selected = self.map.selected if self.map.selected in held else None
        presentation.render_marks(nodes, edges, *self._focus_marks(
            nodes, edges, selected, presentation.graph(nodes)))
        return {"nodes": nodes, "edges": edges, "path": self.path(),
                "details": presentation.focus_details(selected or self.screen["column"],
                                                      columns, transforms, edges, boxes),
                "marked": True, "selected": selected,
                "direction": _COLUMN_FOCUS_DIRECTION, "legend": _COLUMN_FOCUS_LEGEND}


class StructureReading(ReadingCommon):
    """The code index's structure (#1773): the estate's repositories, each opening to its
    packages (indexed directories), modules (indexed files) and symbols, inside it -- the
    index is the architecture, never a register of claims. Between the objects drawn, the
    resolved dependencies the index holds, attributed to the most specific object drawn at
    each end and counted by kind: a collapsed container stands for everything beneath it,
    an open one for nothing of its own (its children carry it), so no relationship is
    counted twice. Expanding and selecting are separate: the Expand/Collapse control opens,
    a click selects."""

    KIND: ClassVar[str] = "structure"
    LABEL: ClassVar[str] = "Code Map"
    #: An application's map (#1826) reads its declared inputs, as the Flow reading does.
    READS: ClassVar[tuple[str, ...]] = FlowReading.READS
    OPENING: ClassVar[dict[str, Any]] = {"level": "structure"}
    NOTHING_PUBLISHED: ClassVar[str] = "The code index publishes no repository."
    #: How the map's Auto-arrange places it: by dependency level, dependents above what they
    #: depend on -- the shared map's levels arrangement.
    ARRANGEMENT: ClassVar[str] = "levels"

    def __init__(self, owner: ObjectMap, **context: Any) -> None:
        """A structure reading of ``owner``; test code shown only when included."""
        super().__init__(owner, **context)
        #: Whether test code (the index's own classification) is drawn.
        self.include_tests = False
        #: The containers its last projection drew, by node id, and each one's parent.
        self.drawn: dict[str, MapContainer] = {}
        self.parent_of: dict[str, str | None] = {}
        #: The dependency pills its last projection drew, to the pair each joins.
        self.pairs: dict[str, tuple[str, str]] = {}
        #: The open containers a focus names, before the map holds them, and whether a
        #: focus named them since the last projection (then they govern; else the map's).
        self.screen_opened: list[str] = []
        self.focused_opened = False
        #: What the screen last read (#1826) -- its structure (open containers, test code) and
        #: that structure's children, dependencies and governance -- kept while it is the same.
        self.structure_read: tuple[Any, ...] | None = None
        #: The details last read, for the screen's structure and the selection they describe.
        self.details_read: tuple[Any, Any, dict[str, Any] | None] | None = None

    def path(self) -> list[dict[str, Any]]:
        """The estate -- or the application the map is of (#1826): one screen, containers
        opening in place."""
        application = self._application()
        if application:
            return [{"value": f"application:{application}", "label": application,
                     "focus": dict(self.OPENING)}]
        return [{"value": "estate", "label": "Estate", "focus": dict(self.OPENING)}]

    def focus(self, focus: dict[str, Any]) -> None:
        """The estate, its open containers (``opened``) and whether test code is drawn. An
        application's map (#1826) opens collapsed, as the estate does: the reader opens what
        they want."""
        self.include_tests = bool(focus.get("include_tests", self.include_tests))
        self.screen = {**self.OPENING, **({"include_tests": True} if self.include_tests else {})}
        if "opened" in focus:
            self.screen_opened = [str(one) for one in focus.get("opened") or []]
            self.focused_opened = True
        self.edge_inspection = None

    def _application(self) -> str | None:
        """The application this map is of (#1826); None on the estate."""
        return str(self.subject["application"]) if self.subject.get("kind") == "application" else None

    def _entries(self) -> dict[str, list[tuple[str, dict[str, Any], dict[str, Any]]]]:
        """The application's declared inputs its own code implements (#1826), by the node of
        the implementing symbol: each one's label, the focus opening its flow on the Flow
        reading, and the row its entry read states (its code_file_id and package_ids)."""
        application = self._application()
        if not application:
            return {}
        flow_key = next((one["flow_key"] for one in self.read.get("flows", [])
                         if one["entry_repository_key"] == application), None)
        entries: dict[str, list[tuple[str, dict[str, Any], dict[str, Any]]]] = {}
        for kind, read, id_key, name_key in FlowReading.DECLARATIONS:
            for row in self.read.get(read, []):
                if (row["application_name"] != application or not row.get("code_symbol_id")
                        or row.get("repository_key") != application or flow_key is None):
                    continue
                label = FlowReading.declaration_label(kind, row[name_key])
                focus = {"reading": FlowReading.KIND, "flow": flow_key, f"{kind}_id": row[id_key]}
                listed = entries.setdefault(f"symbol:{row['code_symbol_id']}", [])
                if all(one[0] != label for one in listed):
                    listed.append((label, focus, row))
        return entries

    def scope(self) -> tuple[list[_Mapped], list[_Mapped]]:
        """The containers drawn and their dependencies, as the last projection read them."""
        return ([({"id": node_id, "kind": held.kind}, None) for node_id, held in self.drawn.items()],
                [({"id": pill}, None) for pill in self.pairs])

    def holds(self, node_id: str) -> bool:
        """Whether its last projection drew the object or dependency named."""
        return node_id in self.drawn or node_id in self.pairs or node_id in self.lineage_ids

    def drill(self, node_id: str) -> None:
        """A container drills nowhere: it opens in place through its control."""

    def double_click(self, node_id: str) -> dict[str, Any] | None:
        """A relationship pill drills into its relationship in place (#1903); an entry point opens
        its operation flow on the Flow reading (#1826); any other symbol its physical code map
        (#1638); anything else is selected."""
        pair = self.pairs.get(node_id)
        if pair is not None:
            self._drill(*pair)
            # The drill clears the map's selection, as every drill does (ReadingCommon): the
            # pill drilled is no longer drawn once its ends open.
            self.map.click(None)
            return None
        entries = self._entries().get(node_id)
        if entries:
            self.map.focus(**entries[0][1])
            return None
        held = self.drawn.get(node_id)
        if held is not None and held.code_symbol_id is not None:
            return {"identity": {"kind": "database_schema", "code_symbol_id": held.code_symbol_id}}
        self.map.click(node_id)
        return None

    def _drill(self, source: str, target: str) -> None:
        """Drill into the relationship from ``source`` to ``target`` in place (#1903): each end
        that holds anything opens to the objects in it that take part -- revealed beside those it
        already shows (selective expansion); an end open to everything it holds stays so. Who
        takes part is the index's: the governed links read over the two ends and their children,
        the complete population, each relationship end at the deepest of them holding it -- an
        end itself for what none of its children holds. The next projection reads the counts
        between what is then drawn."""
        ends = [one for one in (source, target) if one in self.drawn and self.drawn[one].opens]
        if not ends:
            return
        rows = self.control.object_map_structure_children(ends, self.include_tests)
        parent = {str(row["node_id"]): str(row["parent_id"]) for row in rows}
        for row in rows:
            read = MapContainer.read(row)
            self.map.hold_object(read, read.node_id)
        links = self.control.object_map_structure_links([source, target, *parent],
                                                        self.include_tests)

        def at(node: str, end: str) -> bool:
            """Whether ``node`` is the end itself or one of its children."""
            return node == end or parent.get(node) == end

        taking_part: set[str] = set()
        for row in links:
            starts, finishes = str(row["source_node_id"]), str(row["target_node_id"])
            if at(starts, source) and at(finishes, target):
                taking_part |= {one for one in (starts, finishes) if one in parent}
        opened, revealed = self.map.listed("opened"), self.map.listed("revealed")
        # An end open to everything it holds already shows every child taking part.
        everything = {end for end in ends
                      if end in opened and not any(parent.get(one) == end for one in revealed)}
        lists = {key: self.map.listed(key)
                 for key in ("hidden_connections", "hidden_relationships", "shown_neighbours")}
        lists["opened"] = opened + [end for end in ends if end not in opened
                                    and any(parent[one] == end for one in taking_part)]
        added = sorted(one for one in taking_part
                       if one not in revealed and parent[one] not in everything)
        lists["revealed"] = revealed + added
        self.map.hold_lists({key: value for key, value in lists.items() if value})

    def open(self, node_id: str) -> dict[str, Any] | None:
        """A right-click opens a module's or symbol's indexed source file; anything else is
        selected."""
        held = self.drawn.get(node_id)
        if held is not None and held.code_file_id is not None and held.relative_path:
            return self.map.hold_file(MapFile(f"{held.repository_key}/{held.relative_path}")).opening(
                held.start_line)
        self.map.click(node_id)
        return None

    def _visible(self, rows: list[dict[str, Any]], opened: list[str],
                 revealed: set[str]) -> list[dict[str, Any]]:
        """The rows drawn: the estate's children, and the children of each open container
        that is itself drawn -- an open container inside a collapsed one draws nothing. An open
        container holding any ``revealed`` shows only those (#1903), else everything it holds."""
        children: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            children.setdefault(str(row["parent_id"]), []).append(row)
        shown: list[dict[str, Any]] = []
        pending = [""]
        while pending:
            container = pending.pop(0)
            held = children.get(container, [])
            for row in [one for one in held if one["node_id"] in revealed] or held:
                shown.append(row)
                if row["node_id"] in opened:
                    pending.append(str(row["node_id"]))
        return shown

    def project(self) -> dict[str, Any]:
        """The estate as its structure: one read of the children of every open container,
        one of the dependencies between what is drawn."""
        # A focus's open containers govern once; afterwards the map's opened list does, so a
        # press that collapses the last one stays collapsed.
        held_opened = self.map.listed("opened")
        # A focus's names are read as they are (one the index does not hold reads nothing);
        # otherwise the containers the map holds open.
        wanted = list(dict.fromkeys(self.screen_opened if self.focused_opened
                                    else [one for one in held_opened if self._container(one)]))
        self.focused_opened = False
        # What this screen read is kept while its structure is the same (#1826), as the Flow
        # reading keeps its steps and the Object reading its area context: a selection, a zoom
        # or a pan draws again from it; opening, collapsing or test code reads again.
        # What open containers show on their own (#1903): selective expansion.
        revealed = set(self.map.listed("revealed"))
        key = (tuple(wanted), tuple(sorted(revealed)), self.include_tests)
        kept = self.structure_read if self.structure_read and self.structure_read[0] == key else None
        rows = kept[1] if kept else self.control.object_map_structure_children(["", *wanted], self.include_tests)
        visible = self._visible(rows, list(wanted), revealed)
        self.drawn = {}
        self.parent_of = {}
        for row in visible:
            # The map holds one object per container (its state); the facts drawn are this
            # read's, so a container read again with test code included states its new counts.
            read = MapContainer.read(row)
            self.map.hold_object(read, read.node_id)
            self.drawn[read.node_id] = read
            self.parent_of[read.node_id] = str(row["parent_id"]) or None
        # Open: what is drawn, and an open container inside a collapsed one, kept for when its
        # holder opens again; every other object-state list as the map holds it (Data Flow's).
        opened = [one for one in wanted if one in self.drawn or self._container(one)]
        lists = {key: self.map.listed(key)
                 for key in ("hidden_connections", "hidden_relationships", "shown_neighbours")}
        lists["opened"] = [one for one in held_opened
                           if not self._container(one) and one not in opened] + opened
        # A revealed object stays revealed while it is drawn: a collapsed container -- minus --
        # draws nothing it held, so it opens again to everything (plus) (#1903).
        lists["revealed"] = [one for one in self.map.listed("revealed") if one in self.drawn]
        self.map.hold_lists({key: value for key, value in lists.items() if value})
        # Every drawn object, open ones included (#1903): each relationship end goes to the deepest
        # drawn object holding it, so an open container is the end of what none of the objects it
        # shows holds -- counted once, never lost.
        frontier = list(self.drawn)
        links = kept[2] if kept else (
            self.control.object_map_structure_links(frontier, self.include_tests) if frontier else [])
        # Each dependency the read states, held by the map (rule item 7): drawn from its object.
        dependencies = [self.map.hold_relationship(StructureDependency.read(row)) for row in links]
        if self._application():
            dependencies = self._application_scope(dependencies)
        # Governance (Phase 5): each canonical claim at the most specific drawn object holding
        # its owner -- open ones included, so an open container counts only its own -- by outcome.
        governance = kept[3] if kept else (
            self.control.object_map_structure_governance(list(self.drawn), self.include_tests)
            if self.drawn else [])
        self.structure_read = (key, rows, links, governance)
        evaluations: dict[str, dict[str, int]] = {}
        for row in governance:
            evaluations.setdefault(str(row["node_id"]), {})[str(row["outcome"])] = int(row["claim_count"])
        presentation = MapPresentation(self.map, self.map.current_focus)
        nodes, edges = presentation.structure(
            [(self.drawn[node_id], self.parent_of[node_id]) for node_id in self.drawn],
            set(opened), dependencies, evaluations,
            {node_id: " · ".join(one[0] for one in listed)
             for node_id, listed in self._entries().items()},
            {kind: self.map.flagged(state) for kind, state in self.CONTROL_STATES.items()})
        # The database boxes' line controls (#1887): a box's own lines, and those of what it
        # holds, each hidden on its own; every structure box owns its lines.
        held = {node_id for node_id in self.drawn if self.parent_of[node_id]}
        presentation.drop_hidden_lines(nodes, edges, self.map.flagged("hidden_connections"),
                                       self.map.flagged("hidden_relationships"), held)
        # A double click zooms the view to a box (#1899) -- the Console's own presentation, the
        # map unchanged: a repository, directory or file, and any structural container -- a
        # class -- even a symbol. An entry point opens its operation flow and any other symbol
        # its code map (double_click): they drill, by their purpose.
        entries = self._entries()
        for node in nodes:
            drawn = self.drawn.get(node["id"])
            if drawn is not None and node["id"] not in entries and (
                    drawn.code_symbol_id is None or drawn.opens):
                node["double"] = "zoom"
        self.pairs = dict(presentation.structure_pills)
        self.lineage_ids = set(self.pairs)
        self._retain(presentation)
        return {"nodes": nodes, "edges": edges, "path": self.path(),
                "details": self._details(nodes),
                "notice": "" if self.drawn else self.NOTHING_PUBLISHED,
                "actions": [presentation.test_code_action(self.include_tests)],
                "selected": self._highlighted(presentation, nodes, edges),
                # Auto-arrange by dependency level (Structure101's levelized structure).
                "arrangement": self.ARRANGEMENT}

    def _application_scope(self, dependencies: list[Any]) -> list[Any]:
        """An application's map (#1826): its own repository with everything open inside it,
        and each other repository a dependency of it reaches -- collapsed, as the estate draws
        it, or open on what it reaches, inside it; no other repository, and no dependency
        between two others."""
        root = f"repository:{self._application()}"

        def holders(node_id: str) -> list[str]:
            """The containers holding a drawn object, innermost first."""
            chain: list[str] = []
            while self.parent_of.get(node_id):
                node_id = str(self.parent_of[node_id])
                chain.append(node_id)
            return chain

        own = {node_id for node_id in self.drawn if ([node_id, *holders(node_id)])[-1] == root}
        reached = {end for dependency in dependencies
                   for near, end in ((dependency.source_node_id, dependency.target_node_id),
                                     (dependency.target_node_id, dependency.source_node_id))
                   if near in own and end not in own}
        # What a dependency reaches inside an open repository is drawn inside it: the
        # containers holding it are kept with it.
        kept = own | reached | {up for end in reached for up in holders(end)}
        self.drawn = {node_id: held for node_id, held in self.drawn.items() if node_id in kept}
        self.parent_of = {node_id: parent for node_id, parent in self.parent_of.items()
                          if node_id in kept}
        return [one for one in dependencies
                if one.source_node_id in kept and one.target_node_id in kept]

    def _container(self, name: str) -> bool:
        """Whether a name the map holds is one of this reading's structural containers -- the
        held object's own answer, never its name's form."""
        return self.map.holds_object(name) and isinstance(self.map.object_named(name), MapContainer)

    def _details(self, nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
        """The selection's details: a container's facts -- a repository's application, its
        canonical claims -- or a dependency's relationships; with nothing selected, the
        estate's governance deficiencies. Read once for a structure and a selection (#1826):
        drawing again with the same ones reads nothing."""
        selected = self.map.selected or ""
        structure = self.structure_read[0] if self.structure_read else None
        if self.details_read and self.details_read[:2] == (structure, selected):
            return self.details_read[2]
        details = self._read_details(nodes, selected)
        self.details_read = (structure, selected, details)
        return details

    def _read_details(self, nodes: list[dict[str, Any]], selected: str) -> dict[str, Any] | None:
        """The details of ``selected`` -- nothing selected, the estate's -- as their reads state."""
        if not selected:
            return MapPresentation.estate_details(
                self.control.object_map_structure_governance([], self.include_tests, ""),
                self.control.object_map_application(None))
        held = self.drawn.get(selected)
        if held is not None:
            claims = self.control.object_map_structure_governance(
                list(self.drawn), self.include_tests, held.node_id)
            application = (self.control.object_map_application(held.repository_key)
                           if held.kind == "repository" else [])
            registered = next((one["name"] for one in application
                               if one["item_kind"] == "application"), None)
            capabilities = (self.control.get_application_capabilities(registered)
                            if registered else [])
            return MapPresentation.structure_details(held, claims, application, capabilities)
        pair = self.pairs.get(selected)
        if pair is None:
            return None
        opened = set(self.map.listed("opened"))
        evidence = self.control.object_map_structure_links(
            [node_id for node_id in self.drawn if node_id not in opened],
            self.include_tests, {"source": pair[0], "target": pair[1]})
        names = {node["id"]: node.get("label", node["id"]) for node in nodes}
        return MapPresentation.structure_evidence(pair[0], pair[1], names, evidence)


#: The three projection kinds, as the reading abstraction declares them: the two an
#: architecture subject holds as its readings, and the one a schema subject opens.
OBJECT_PROJECTION: Final = ObjectReading.KIND
SCHEMA_PROJECTION: Final = SchemaReading.KIND
FLOW_PROJECTION: Final = FlowReading.KIND
#: The architecture's Data Flow reading (#1642), beside its Object reading.
DATA_FLOW_PROJECTION: Final = DataFlowReading.KIND
#: The code index's structure (#1773): the estate's opening reading.
STRUCTURE_PROJECTION: Final = StructureReading.KIND
