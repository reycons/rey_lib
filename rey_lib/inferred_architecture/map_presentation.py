"""The presentation of one Map's projection (#1544, #1482 D1): what is drawn and how.

MapPresentation constructs the drawn parts of a reading's screen -- panel headers
and their controls, pills, lineage rows and lines, the legend, the view's actions --
and renders the highlighting the reading decided. A reading builds one per
projection, hands it its facts and screen explicitly, and keeps the
visual-to-semantic answers it returns (``drawn_ids``, ``stands_for``, ``controls``,
``pills``, ``pill_lines``, ``column_rows``, ``lines``, ``flows``) for the gestures
that follow.

**Identity.** A drawn node that stands for a semantic object carries the reading's
semantic id unchanged; only the parts with no identity of their own -- a header
row, a control, a pill, a group heading, a column flow, a foreign-key column line --
get a presentation id, built here.

**Not here.** Canonical facts, semantic identity and scope, which highlighting a
selection means, and what a gesture does are the readings' and the Map's; the Map's
objects and relationships answer through their published operations only.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar, Final

from rey_lib.content import Content
from rey_lib.db.database_objects import data_type_category, parameter_role
from rey_lib.db.postgres_references import (
    CREATE_OPERATIONS, VALUE, carries_forward, derivation_place, expression_head,
)
from rey_lib.inferred_architecture.map_objects import (
    MapApplication, MapClass, MapCodeFunction, MapCodeParameter, MapLocalVariable, MapReturnSite,
)
from rey_lib.inferred_architecture.map_relationship import (
    Derivation, IndexReference, MapRelationship,
)

if TYPE_CHECKING:
    from rey_lib.inferred_architecture.architecture_objects import ArchitectureObject

__all__ = ["MapPresentation"]

#: The +/- on a box (#1426): a click shows or hides the object's columns. Each box
#: action is named by its prefix and its owner (#1646); the Console draws it.
_TOGGLE: Final = "toggle:"
#: The connections control on a header row (#1426): a click hides or restores
#: every line into or out of the object, nothing else.
_LINKS: Final = "links:"
#: The relationships control on a header row (#1426): a click hides or restores
#: the object's header-to-header lines only; its column lines stay.
_RELATIONS: Final = "relations:"
#: The per-object visibility toggle for its immediate relations in this map.
_NEIGHBOURS: Final = "neighbours:"
#: A boundary panel's row for another area's object (#1633).
_ROW: Final = "row:"
#: Each header control that hides a kind of line (#1426), and the focus key that
#: holds the objects whose lines of that kind are hidden: the connections control
#: the column-to-column lines, the relationships control the header-to-header ones.
_HIDDEN_LINES: Final = ((_LINKS, "hidden_connections"), (_RELATIONS, "hidden_relationships"))
#: A box's own projected parts, never marked for a selection: its group headings. Its
#: header and controls are the Console map box's own and are never projected (#1646).
_BOX_PARTS: Final = frozenset({"group"})
#: A level-1 column flow (#1426): input column -> output column, its transforms hidden.
_COLUMN_FLOW_EDGE: Final = "column_flow:"
#: One column pair of a foreign key drawn between rows or boxes (#1426).
_FK_COLUMN_EDGE: Final = "fk_column:"
#: The toolbar toggle that shows derivation detail (#1426, the user's ruling).
_DERIVATION_DETAIL_LABEL: Final = "Transforms"
#: The operation a line with none published reads as: Python code invoking a
#: routine calls it; a routine's read selects.
_PILL_KIND_LABELS: Final = {"invoke": "call", "read": "select"}
#: The lines that are a column's, never an object's relationship (#1477).
_COLUMN_LINE_KINDS: Final = frozenset({"derivation", "foreign_key"})
#: The map's visibility toggles (#1426 Map Options), in the pill's order: what a
#: toggle is ``on``, the focus key holding what is hidden, and the value it hides.
_GENERATION_TOGGLES: Final = (("first_order", "hidden_generations", 1),
                              ("second_order", "hidden_generations", 2))
_TYPE_TOGGLES: Final = (("tables", "hidden_object_types", "table"),
                        ("views", "hidden_object_types", "view"),
                        ("functions", "hidden_object_types", "function"),
                        ("procedures", "hidden_object_types", "procedure"))
#: The acts of the whole view's declared actions (#1426, #1151): on its opened
#: panels, and on its hidden connections.
_EXPAND: Final = "expand"
_COLLAPSE: Final = "collapse"
_HIDE: Final = "hide"
_SHOW: Final = "show"
#: A function's parameter groups (#1426), in panel order: each group's heading
#: and the parameter roles it holds (``parameter_role`` of the member's mode).
#: An INOUT parameter (``input_output``) is in both groups (#1451).
_PARAMETER_GROUPS: Final = (("inputs:", "Inputs", frozenset({"input", "input_output"})),
                            ("outputs:", "Outputs", frozenset({"output", "input_output"})))
#: The key flags a column row shows (#1440): primary key, foreign key, unique.
_KEY_FLAGS: Final = ("primary_key", "foreign_key", "unique")
#: A function's return member (#1481): a column of its returned result, shown
#: among its Outputs -- the output role -- yet never a parameter.
_RETURN: Final = "return"
_OUTPUT_ROLE: Final = "output"
#: The kind a declared input's row states (#1650), as a member row states method.
_PARAMETER: Final = "parameter"
#: The node kinds drawn as a table's or view's box (decision (d)).
_OPENABLE: Final = frozenset({"table", "view"})
#: The shape / colour key of each reading's screen.
#: A flow's entry and exits as the flow chart names them (#1453).
_FLOW_START: Final = "Start"
_FLOW_FAILED: Final = "Failed / refused"
_FLOW_COMPLETE: Final = "Complete / return"
_FLOW_AWAIT: Final = "Await next request"
#: A refusal on the process route (#1453).
_FLOW_REFUSED: Final = "Refused"
#: A claim's details rows (#1119): each label and the held logical object's field it shows.
_CLAIM_ROWS: Final = (("Object", "object_key"), ("Responsibility", "responsibility"),
                      ("Evaluation", "evaluation_outcome"), ("Why", "evaluation_reason"),
                      ("Owner file", "owner_subject_id"), ("Kind", "owner_kind"),
                      ("Public seam", "public_seam"), ("Must not bypass", "must_not_bypass"),
                      ("Consumer files", "consumer_files"), ("Dependencies", "dependencies"),
                      ("Unresolved edges", "unresolved_edges"))
_FLOW_CHART_LEGEND: Final = (
    {"label": "Start / return", "shape": "ellipse", "color": "var(--good)"},
    {"label": "Activity / subprocess", "shape": "round-rectangle", "color": "#7a8794"},
    {"label": "Decision / loop", "shape": "diamond", "color": "#c79a2b"},
    {"label": "Static primary route", "shape": "line", "color": "var(--accent)"},
    {"label": "Alternative route", "shape": "line", "color": "var(--muted)"},
    {"label": "Failure / refusal", "shape": "line", "color": "var(--bad)"},
)
_OBJECT_LEGEND: Final = (
    {"label": "Architecture area", "shape": "ellipse", "color": "#4a6fa5"},
    {"label": "Object — unevaluated", "shape": "round-rectangle", "color": "#7a8794"},
    {"label": "Object — supported", "shape": "round-rectangle", "color": "#3f9b5f"},
    {"label": "Object — unprovable", "shape": "round-rectangle", "color": "#c79a2b"},
    {"label": "Object — contradicted", "shape": "round-rectangle", "color": "#c0453b"},
    {"label": "Selected / first-order links", "shape": "line",
     "color": "var(--selected-edge, var(--accent))"},
    {"label": "Second-order links", "shape": "line",
     "color": "var(--progress-fill, var(--accent))"},
)


class RelationshipPill:
    """One relationship line's pill (#1477, #1745): a presentation object -- never held by
    ObjectMap -- standing for the held relationship whose line it is drawn on.

    It owns its presentation identity (its id and its two half lines' ids), its
    relationship association (the line it draws and the held relationship's identity) and
    its presentation properties (its label, and its role: a relationship whose operations
    change no data -- a call, a read, a reference -- is drawn without the transform's
    icon). MapPresentation composes pills; what a pill is drawn as is the pill's own.
    """

    #: Its id is the line's, prefixed; its two halves are the line's id with a suffix:
    #: in from the line's source, out to the line's target.
    PREFIX: ClassVar[str] = "pill:"
    INTO: ClassVar[str] = ":to-pill"
    OUT_OF: ClassVar[str] = ":from-pill"
    #: The role of a pill whose relationship changes no data.
    ROLE: ClassVar[str] = "relationship"

    def __init__(self, line: dict[str, Any], relationship: tuple[Any, ...], label: str,
                 changes_data: bool) -> None:
        """The pill on ``line`` -- the held ``relationship``'s, by its identity --
        labelled ``label``; ``changes_data`` as the relationship states it."""
        self.line = line
        self.relationship = relationship
        self.label = label
        self.changes_data = changes_data

    @property
    def id(self) -> str:
        """Its presentation id: the line's, prefixed."""
        return f"{self.PREFIX}{self.line['id']}"

    @property
    def half_ids(self) -> tuple[str, str]:
        """Its two half lines' ids: in from the line's source, out to its target."""
        return f"{self.line['id']}{self.INTO}", f"{self.line['id']}{self.OUT_OF}"

    def node(self, parent: str | None = None) -> dict[str, Any]:
        """The node it is drawn as: the transform node, inline on its line -- a display
        object inside ``parent``, the innermost container holding both its ends (#1826),
        none where no container holds both."""
        return {"id": self.id, "kind": "transform", "relationship": self.line["id"],
                "label": self.label, **({"role": self.ROLE} if not self.changes_data else {}),
                **({"parent": parent} if parent else {})}

    @staticmethod
    def container(source: str, target: str, parent_of: dict[str, str | None]) -> str | None:
        """The innermost container holding both ``source`` and ``target`` (#1826): the
        first of the source's enclosing containers that also encloses the target, as
        ``parent_of`` states each drawn node's container; None where none holds both."""
        def enclosing(node_id: str) -> list[str]:
            chain: list[str] = []
            container = parent_of.get(node_id)
            while container:
                chain.append(container)
                container = parent_of.get(container)
            return chain

        around_target = set(enclosing(target))
        return next((one for one in enclosing(source) if one in around_target), None)

    def halves(self) -> list[dict[str, Any]]:
        """Its line's two halves through it, each the line's facts but its operations."""
        into, out_of = self.half_ids
        halves = [{**self.line, "id": into, "target": self.id},
                  {**self.line, "id": out_of, "source": self.id}]
        for half in halves:
            half.pop("operations", None)
        return halves


class MapPresentation:
    """The drawn parts of one projection of one Map, and the answers gestures on them
    need -- built per projection by the reading that projects, never kept."""

    def __init__(self, owner: Any, focus: dict[str, Any]) -> None:
        """A projection of the Map ``owner`` -- used through its published operations
        only -- on its current ``focus``."""
        self.map = owner
        self.focus = focus
        #: The drawn ids its screen selects but never opens or drills (#1426).
        self.drawn_ids: set[str] = set()
        #: The member rows drawn only because a line names them (#1560): a class not
        #: expanded shows these alone.
        self.connected_rows: set[str] = set()
        #: Each drawn part standing for an object -- a header row, a control, a
        #: group heading or display row -- to that object.
        self.stands_for: dict[str, str] = {}
        #: Each drawn control to what it is and the object it is on: (control kind, object)
        #: -- what pressing it means is the reading's (#1552).
        self.controls: dict[str, tuple[str, str]] = {}
        #: The relationship pills drawn (#1477, #1745), by id: each its own presentation
        #: object -- its identity, its relationship and its line, what it is drawn as.
        self.pills: dict[str, RelationshipPill] = {}
        #: Each structural dependency's count pill (#1773), to the pair of objects it joins.
        self.structure_pills: dict[str, tuple[str, str]] = {}
        #: The column rows drawn: a double-click focuses one.
        self.column_rows: set[str] = set()
        #: Each drawn lineage line to the relationship it is (#1551): a derivation step,
        #: a foreign-key column pair -- by the relationship's identity, never its facts.
        self.lines: dict[str, tuple[Any, ...]] = {}
        #: Each drawn column flow to the members it runs through, in order (#1551).
        self.flows: dict[str, tuple[str, ...]] = {}

    # -- display formatting --------------------------------------------------------

    @staticmethod
    def transform_label(role: str, expression: str | None, key: str) -> str:
        """A transform's short label (#1426): where it sits, what it produces and from
        what. A value transform reads ``definition.ai ← jsonb_build_object``; a join,
        filter or group is its role. Both readings are #1425's analyser's own
        (``derivation_place``, ``expression_head``)."""
        if role != VALUE:
            return role
        place, name = derivation_place(key, role)
        applies = expression_head(expression or "") or role
        if not name:
            return f"{role} → {applies}"
        return f"{place + '.' if place else ''}{name} ← {applies}"

    @staticmethod
    def transforms_anything(role: str, expression: str | None) -> bool:
        """Whether a transform is drawn (#1426): every one but a value that only
        carries a column forward -- its line runs column to column instead."""
        return not (role == VALUE and carries_forward(expression or ""))

    @staticmethod
    def _operation_label(operation: str, created: str = "") -> str:
        """An operation as its pill shows it, upper-cased; one that creates also names
        the panel kind it creates."""
        word = operation.replace("_", " ").upper()
        return f"{word} {created.upper()}" if operation in CREATE_OPERATIONS and created else word

    @staticmethod
    def _code(name: str, text: Any, language: Any) -> Any:
        """A code fragment as its details row's value (#1577): Content in the language
        its owner states -- the provider's for database code, the file's for source
        code -- which the shared viewer draws. A fragment whose owner states no
        language stays its text: nothing here decides one."""
        if not text or not language:
            return text
        return Content(name=name, text=str(text), language=str(language)).projection()["content"]

    @staticmethod
    def _evidence_rows(edge: dict[str, Any]) -> list[list[Any]]:
        """A derivation's evidence, one details row each."""
        return [["Evidence", f"{evidence['fact_source']} · {evidence['resolution']}"
                             f" · {evidence['evidence']}"]
                for evidence in edge.get("evidence") or []]

    @staticmethod
    def _key_flags(column: str, keys: dict[str, frozenset[str]] | None) -> dict[str, bool]:
        """A column row's key flags, from the keys its owner states (a table's own); an
        owner stating none (a view, a routine, an index-only object) flags none."""
        return {flag: column in (keys or {}).get(flag, ()) for flag in _KEY_FLAGS}

    # -- highlighting, as the reading decided it -----------------------------------

    @staticmethod
    def graph(nodes: list[dict[str, Any]]) -> dict[str, Any]:
        """What it drew, as a reading decides highlighting by it (#1552) -- never what a
        mark means: the panels, each panel row's panel, each drawn part's parent, the
        nodes drawn between objects (transforms, pills), a box's own parts, the display
        rows standing for a member, and the column rows."""
        panels = {node["id"] for node in nodes if node.get("expandable")}
        return {"panels": panels,
                "holders": {node["id"]: node["parent"] for node in nodes
                            if node.get("parent") in panels},
                "parents": {node["id"]: node["parent"] for node in nodes if node.get("parent")},
                "between": {node["id"] for node in nodes if node.get("kind") == "transform"},
                "parts": {node["id"] for node in nodes if node["kind"] in _BOX_PARTS},
                "stands": {node["id"]: node["member"] for node in nodes if node.get("member")},
                "columns": {node["id"] for node in nodes if node.get("kind") == "column"}}

    @staticmethod
    def render_marks(nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                     node_marks: dict[str, list[str]], edge_marks: dict[str, list[str]]) -> None:
        """Draw the highlighting the reading decided: each node's and edge's marks, or
        none."""
        for node in nodes:
            node["highlight"] = list(node_marks.get(node["id"], []))
        for edge in edges:
            edge["highlight"] = list(edge_marks.get(edge["id"], []))

    # -- the legend and the view's actions -----------------------------------------

    @staticmethod
    def object_legend() -> list[dict[str, str]]:
        """The shape / colour key of the architecture's screens."""
        return [dict(one) for one in _OBJECT_LEGEND]

    @staticmethod
    def flow_legend(focus: dict[str, Any]) -> list[dict[str, str]]:
        """The shape / colour key of a flow screen on ``focus``."""
        if focus.get("flow") and not focus.get("detail"):
            return [dict(one) for one in _FLOW_CHART_LEGEND]
        detail = bool(focus.get("detail"))
        return [
            {"label": "Application / entry point", "shape": "ellipse", "color": "#4a6fa5"},
            {"label": "Entry symbol", "shape": "round-rectangle", "color": "#3f9b5f"},
            {"label": "Statement / call" if detail else "Operation / object interaction",
             "shape": "round-rectangle", "color": "#7a8794"},
            {"label": "Indexing boundary", "shape": "round-rectangle", "color": "#c79a2b"},
            {"label": "Control transition" if detail else "Indexed normal path",
             "shape": "line", "color": "var(--muted)"},
            {"label": "Partial indexed path", "shape": "line", "color": "#c79a2b"},
            {"label": "Selected / adjacent steps", "shape": "line",
             "color": "var(--selected-edge, var(--accent))"},
        ]

    def view_actions(self, openable: list[dict[str, Any]], panels: list[dict[str, Any]],
                     focused: bool, listed: dict[str, str], *,
                     kinds: tuple[tuple[str, str, str], ...] | None = None,
                     lines: tuple[tuple[str, str], ...] = _HIDDEN_LINES) -> dict[str, Any]:
        """The whole view's controls (#1426), as declared actions (#1151): each its role
        and the complete command that takes it -- the generation toggles where the map
        is ``focused`` on one object, the object-type toggles, the +/- that applies
        now, and hiding or showing every shown object's lines. ``listed`` names each
        openable object as the reading lists it in the opened list."""
        # ``kinds`` and ``lines``: the object-type toggles and the line kinds a map offers --
        # a database map's all of them; the architecture map (#1633) none and its
        # relationship lines only.
        actions: list[dict[str, Any]] = []
        kinds = _TYPE_TOGGLES if kinds is None else kinds
        for on, key, value in (_GENERATION_TOGGLES if focused else ()) + kinds:
            hidden_values = list(self.focus.get(key) or [])
            hidden = value in hidden_values
            values = ([one for one in hidden_values if one != value] if hidden
                      else hidden_values + [value])
            focus = {name: held for name, held in self.focus.items() if name != key}
            actions.append({"role": {"act": _SHOW if hidden else _HIDE, "on": on},
                            "command": {"command": "focus", "focus": {
                                **focus, **({key: sorted(values)} if values else {})}}})
        if openable:
            every = [listed[element["id"]] for element in openable]
            opened = self.map.flagged("opened")
            closed = any(element["id"] not in opened and listed[element["id"]] not in opened
                         for element in openable)
            # A hidden object stays as open or closed as it was.
            kept = [one for one in self.focus.get("opened") or []
                    if one not in every and not any(one == element["id"] for element in openable)]
            actions.append({"role": {"act": _EXPAND if closed else _COLLAPSE, "on": "opened"},
                            "command": {"command": "focus", "focus": {
                                **self.focus, "opened": (every if closed else []) + kept}}})
        objects = [element["id"] for element in openable + panels]
        # Column lines and header lines each hide on their own (#1426).
        for _, on in lines if objects else ():
            hidden = bool(self.focus.get(on))
            focus = {key: value for key, value in self.focus.items() if key != on}
            actions.append({"role": {"act": _SHOW if hidden else _HIDE, "on": on},
                            "command": {"command": "focus", "focus": {
                                **focus, **({} if hidden else {on: objects})}}})
        return {"actions": actions} if actions else {}

    @staticmethod
    def lineage_toggle(pressed: bool, press: dict[str, Any]) -> dict[str, Any]:
        """The toolbar's Transforms toggle: whether it is on, and the focus a press sends."""
        return {"id": "lineage", "label": _DERIVATION_DETAIL_LABEL, "pressed": pressed,
                "focus": dict(press)}

    # -- panels ----------------------------------------------------------------------

    def er_headers(self, nodes: list[dict[str, Any]], openable: list[dict[str, Any]],
                   expanded: set[str], panels: list[dict[str, Any]],
                   identities: dict[str, tuple[str, str, str]],
                   code_objects: set[str], states: dict[str, set[str]],
                   controlled: set[str] | None = None) -> None:
        """Every table, view and function one box (#1426, #1646): its type and its title
        -- its object's own name, its qualified name (its ``identities`` entry as the
        reading names it) on hover (#1654) -- and
        the actions it supports: a table's or view's +/-, and the controls that hide or
        restore its column lines and its header lines, each on its own, each named by the
        id a press on it is resolved by. The Console's map box draws the box. Only the
        ``controlled`` boxes (every box where None) support those actions. ``code_objects``
        are the drawn objects the reading holds as code objects; ``states`` the objects
        each kind of control is pressed for, as the reading states them."""
        boxes = {element["id"] for element in openable}
        code = {element["id"] for element in panels}
        hidden, unrelated, neighbours = states["links"], states["relations"], states["neighbours"]
        for node in list(nodes):
            if node["id"] not in boxes | code:
                continue
            if node["id"] in code_objects:
                # A Python class or function (#1461): its kind; titled by its own name, its
                # dotted identity on hover (#1654).
                qualified = str(node.get("label") or "")
                held = (self.map.object_named(node["id"])
                        if self.map.holds_object(node["id"]) else None)
                title = (held.name if isinstance(held, (MapClass, MapCodeFunction)) and held.name
                         else qualified)
                object_type = str((node.get("identity") or {}).get("object_type") or "")
            else:
                schema, name, object_type = identities[node["id"]]
                qualified = f"{schema}.{name}"
                title = name
                # A table or view panel heads as its panel (#1476): a temporary table
                # as a table; its identity keeps its own type.
                object_type = node["kind"] if node.get("kind") in _OPENABLE else object_type
            node["expandable"] = True
            node["expanded"] = node["id"] in expanded
            self._title(node, title, qualified)
            node["object_type"] = object_type
            if controlled is not None and node["id"] not in controlled:
                node["actions"] = []
                continue
            actions = ([self._action(node["id"], "toggle", "toggle_object_columns", 0,
                                     node["id"] in expanded, expanded=node["id"] in expanded)]
                       if node["id"] in boxes else [])
            actions += [
                self._action(node["id"], "links", "hide_connections", 1,
                             node["id"] not in hidden, hidden=node["id"] in hidden),
                self._action(node["id"], "relations", "hide_relationships", 2,
                             node["id"] not in unrelated, hidden=node["id"] in unrelated),
                self._action(node["id"], "neighbours", "toggle_immediate_relations", 3,
                             node["id"] in neighbours)]
            node["actions"] = actions

    #: Each box action's id prefix, by its kind: the id a press on it is resolved by.
    _ACTION_IDS: ClassVar[dict[str, str]] = {
        "toggle": _TOGGLE, "links": _LINKS, "relations": _RELATIONS, "neighbours": _NEIGHBOURS}

    def _action(self, owner: str, kind: str, action_id: str, ordinal: int, pressed: bool,
                **state: bool) -> dict[str, Any]:
        """One action a box or a row supports (#1646): its kind, its registered action,
        its place among the owner's actions, whether it is pressed and the state it
        shows -- named by the id a press on it is resolved by (``control_for``)."""
        control = f"{self._ACTION_IDS[kind]}{owner}"
        self._stands(control, owner, kind)
        return {"id": control, "kind": kind, "action_id": action_id, "ordinal": ordinal,
                "pressed": pressed, **state}

    def architecture_panels(self, nodes: list[dict[str, Any]], unrelated: set[str],
                            hints: dict[str, str] | None = None,
                            summaries: dict[str, str] | None = None,
                            evaluations: dict[str, dict[str, int]] | None = None,
                            controlled: set[str] | None = None,
                            openable: set[str] | None = None,
                            opened: set[str] | None = None) -> None:
        """Every area and logical object one panel (#1633), in the database panels'
        language: a header row with its label -- its published description (``hints``:
        an area's purpose statement, an object's responsibility) as the header's rollover,
        never drawn text -- what it holds where the reading summarises it (``summaries``),
        its objects' evaluations counted (``evaluations``), and -- on the ``controlled``
        boxes, every box where None -- the relationship action, which hides or restores
        that box's lines (``unrelated``: the objects whose relationships are hidden, as the
        reading states them). An ``openable`` box also supports the +/- a table's box
        does (#1654): it opens in place to show what it holds, or closes (``opened``: the
        boxes the reading states are open). The Console's map box draws the box."""
        hints = hints or {}
        summaries = summaries or {}
        openable = openable or set()
        opened = opened or set()
        for node in list(nodes):
            # A logical object already a box of its class (er_headers) keeps that one.
            if node.get("parent") or node["kind"] not in ("area", "claim") or "title" in node:
                continue
            is_open = node["id"] in openable and node["id"] in opened
            node["expandable"] = True
            node["expanded"] = is_open
            node["title"] = node.get("label") or ""
            hint = hints.get(node["id"]) or node.get("statement") or ""
            if hint:
                node["hint"] = hint
            if summaries.get(node["id"]):
                node["summary"] = summaries[node["id"]]
            # Its objects' evaluations, each outcome counted (#1633).
            counts = (evaluations or {}).get(node["id"])
            if counts:
                node["evaluation"] = dict(counts)
            if controlled is not None and node["id"] not in controlled:
                node["actions"] = []
                continue
            # An Estate area's +/- reads Expand/Collapse (#1636): the same toggle and opened
            # state, its own registered action.
            toggle = ([self._action(node["id"], "toggle", "toggle_area_objects", 0,
                                    is_open, expanded=is_open)]
                      if node["id"] in openable else [])
            node["actions"] = [*toggle, self._action(
                node["id"], "relations", "hide_relationships", len(toggle),
                node["id"] not in unrelated, hidden=node["id"] in unrelated)]

    def area_rows(self, nodes: list[dict[str, Any]],
                  held: dict[str, list[tuple[str, str, str]]]) -> None:
        """On the estate (#1654), each opened area shows what it holds in place: a row per
        object placed in it -- ``held``: for each opened area's node, ``(object id,
        label, evaluation)`` in its published order -- each row standing for its object,
        so a press on it is that object's. An object placed in several areas is a row in
        each (#1636 ruling): one held object, never a primary area invented. The rows
        follow the box's evaluation bar."""
        for area, objects in held.items():
            for at, (logical, label, outcome) in enumerate(objects, start=3):
                row = f"{_ROW}{logical}@{area}"
                nodes.append({"id": row, "kind": "column", "parent": area, "label": label,
                              "outcome": outcome, "ordinal": at})
                self._stands(row, logical)

    def boundary_rows(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                      ends: dict[str, tuple[str, str, str, str]]) -> None:
        """On an area's screen (#1633), each other area it works with is a boundary panel
        whose rows are that area's objects the relationships reach: ``ends`` names, for
        each line to another area, the end it reaches there -- (the area's node, the
        object's id, its label, its evaluation). The line is drawn to that row; the row
        stands for its object."""
        rows: dict[str, dict[str, Any]] = {}
        for edge in edges:
            end = ends.get(edge["id"])
            if end is None:
                continue
            area, logical, label, outcome = end
            row = f"{_ROW}{logical}@{area}"
            if row not in rows:
                rows[row] = {"id": row, "kind": "column", "parent": area, "label": label,
                             "outcome": outcome, "ordinal": len(rows) + 2}
                self._stands(row, logical)
            if edge["target"] == area:
                edge["target"] = row
            elif edge["source"] == area:
                edge["source"] = row
        nodes.extend(rows.values())

    def _stands(self, drawn: str, element: str, control: str = "") -> None:
        """Record a drawn part standing for ``element``; a control also which control it is."""
        self.drawn_ids.add(drawn)
        self.stands_for[drawn] = element
        if control:
            self.controls[drawn] = (control, element)

    # -- the architecture's screens (#1119) ---------------------------------------------

    @staticmethod
    def architecture(level: str | None, elements: list[tuple[dict[str, Any], Any]],
                     relations: list[tuple[dict[str, Any], Any]],
                     ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The reading's scope drawn: on an area or object screen each claim with its
        evaluation outcome and each relationship whether it is direct; on the estate each
        area with its claim and relationship counts and each link its weight -- each line
        as its held relationship states it (#1699). Each element keeps the reading's
        semantic identity."""
        if level in ("area", "object"):
            # Each logical object's evaluation as its held object states it (#1702).
            nodes = [element if held is None or element["kind"] != "claim" else
                     {**element, "outcome": held.evaluation_outcome}
                     for element, held in elements]
            edges = [{**line, "direct": relationship.is_direct}
                     for line, relationship in relations]
            return nodes, edges
        # The estate: each area with its published counts and its purpose statement (#1633:
        # the statement is its panel header's rollover hint), each link its weight.
        nodes = [{**element, "claim_count": area.claim_count,
                  "internal_relationship_count": area.internal_relationship_count,
                  "crossing_relationship_count": area.crossing_relationship_count,
                  "statement": area.statement}
                 for element, area in elements]
        edges = [{**line, "weight": link.relationship_count,
                  "direct": bool(link.direct_relationship_count)}
                 for line, link in relations]
        return nodes, edges

    # -- an operation's data flow (#1642) --------------------------------------------------

    def data_flow(self, panels: list[tuple[str, str, str, list[tuple[str, Any]], Any]],
                  lines: list[tuple[str, str, str]],
                  ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """An operation's Data Flow drawn in the Object Map's own parts (#1642): each
        operation the reading states a panel -- its header row and a row per held fact
        object (#1700) -- and each movement the reading established a call line from the
        row it leaves to the row, or the box, it reaches. ``panels`` are ``(id, label,
        object_type, rows, returns)``, each row ``(row id, held object)``: a declared
        input (MapCodeParameter) reads ``name: annotation``, an assigned local
        (MapLocalVariable) ``name =``, a return (MapReturnSite) ``return name: returns``;
        ``lines`` are ``(id, source, target)``. Rows are selected, never drilled. The
        Console's map box draws each box."""
        nodes: list[dict[str, Any]] = []
        for panel, label, object_type, rows, returns in panels:
            nodes.append({"id": panel, "kind": "code", "label": label, "expandable": True,
                          "expanded": True, "title": label, "object_type": object_type,
                          "actions": []})
            for ordinal, (row, held) in enumerate(rows, start=1):
                # An input or a return reads with its annotation exactly as written.
                if isinstance(held, MapLocalVariable):
                    text = f"{held.name} ="
                elif isinstance(held, MapReturnSite):
                    text = f"return {held.value_chain or held.value_kind or ''}"
                    text = f"{text}: {returns}" if returns else text
                else:
                    text = f"{held.name}: {held.annotation}" if held.annotation else held.name
                nodes.append({"id": row, "kind": "column", "role": "member", "parent": panel,
                              "label": text, "ordinal": ordinal,
                              # An input row is a parameter (#1650): its kind, as a member
                              # row states method.
                              **({"member_kind": _PARAMETER}
                                 if isinstance(held, MapCodeParameter) else {})})
                self.drawn_ids.add(row)
        edges = [{"id": line, "kind": "call", "direct": True, "source": source,
                  "target": target} for line, source, target in lines]
        self.drawn_ids |= {edge["id"] for edge in edges}
        return nodes, edges

    @staticmethod
    def evidence_details(kind: str, source: Any, target: Any,
                         evidence: list[dict[str, Any]] | None) -> dict[str, Any]:
        """A selected relationship, as rows: its kind and ends, then -- once inspected --
        each indexed call / reference site; before that a hint to inspect it."""
        rows = [["Relationship", kind], ["Source", source], ["Target", target]]
        if evidence is None:
            return {"rows": rows, "hint": "Double-click for indexed call/reference evidence."}
        if not evidence:
            rows.append(["Evidence", "No indexed call/reference locations are available."])
        for index, site in enumerate(evidence, 1):
            location = f"{site['repository_key']}/{site['relative_path']}"
            if site.get("source_line", 0) > 0:
                location += f":{site['source_line']}"
            rows.append([f"Evidence {index}",
                         f"{site['edge_kind']}: {site['source_identity']} → "
                         f"{site['target_identity']}\n{location}"])
        return {"rows": rows}

    @staticmethod
    def claim_details(claim: ArchitectureObject) -> dict[str, Any]:
        """A focused logical object, as rows of what its held object states (#1702)."""
        return {"rows": [[label, getattr(claim, field)] for label, field in _CLAIM_ROWS]}

    # -- the flow charts (#1304, #1453) --------------------------------------------------

    @staticmethod
    def flow_chart(nodes: list[dict[str, Any]], process: dict[str, Any] | None,
                   awaiting: set[str]) -> list[dict[str, Any]]:
        """A flow screen's nodes as the chart reads them (#1453).

        Every screen: the entry is the start, an exit a failure, a wait for the next
        request, or a completion; each node states whether it has a resolved callee
        (never the entry) and whether its details can open. On the process route a
        refusal is named so, a step grouped on an input carries the input's label
        and stands on its own -- the input groups are not drawn there.
        """
        groups = {node["id"]: node.get("label") or "" for node in nodes
                  if node["kind"] == "participant"}
        roles = (process or {}).get("nodes") or {}
        shown: list[dict[str, Any]] = []
        for node in nodes:
            if process is not None and node["kind"] == "participant":
                continue
            label = node.get("label")
            if node["kind"] == "activity_entry":
                label = _FLOW_START
            elif node["kind"] == "activity_exit":
                label = (_FLOW_FAILED if roles.get(node["id"]) == "failure"
                         else _FLOW_AWAIT if node["id"] in awaiting else _FLOW_COMPLETE)
            elif process is not None and node["kind"] == "raise":
                label = _FLOW_REFUSED
            elif process is not None and node.get("parent"):
                label = f"{groups.get(node['parent'], '')}\n{label or ''}"
            one = {**node, "label": label,
                   "has_callee": bool(node.get("target_symbol_id"))
                   and node["kind"] != "activity_entry",
                   "can_open_details": bool(node.get("target_symbol_id")
                                            or node.get("expand_symbol_id"))}
            if process is not None:
                one.pop("parent", None)
            shown.append(one)
        return shown

    @staticmethod
    def call_site_details(site: dict[str, Any]) -> dict[str, Any]:
        """The call site a drilled screen came from, as rows."""
        return {"rows": [["Caller", site["caller_symbol_id"]],
                         ["Call site", f"{site['repository_key']}/{site['relative_path']}:"
                                       f"{site['source_line']}"],
                         ["Continuations", site["continuations"]]]}

    @staticmethod
    def transition_details(relation: dict[str, Any], row: dict[str, Any],
                           names: dict[str, Any]) -> dict[str, Any]:
        """A selected transition, as rows: its label, its ends and its indexed evidence."""
        return {"rows": [["Transition", relation["label"]],
                         ["From", names.get(relation["source"])],
                         ["To", names.get(relation["target"])],
                         ["Indexed transitions", row.get("transition_evidence") or [row]],
                         ["Evidence", "Static possible path, not a runtime trace"]]}

    def _expression(self, name: str, node: str) -> Any:
        """A held transform's expression (#1577): Content in the language its provider
        read it in, as the member the map holds publishes both."""
        held = self.map.member(node)
        if held is None:
            return None
        return self._code(name, held.expression, held.language)

    def _source_code(self, name: str, row: dict[str, Any]) -> Any:
        """An indexed source file's code fragment (#1577): Content in its file's own
        language -- the map's file's, File.language -- where the row names its file."""
        if not row.get("repository_key") or not row.get("relative_path"):
            return row.get("text")
        from rey_lib.inferred_architecture.map_objects import MapFile

        held = self.map.hold_file(MapFile(f"{row['repository_key']}/{row['relative_path']}"))
        return self._code(name, row.get("text"), held.language())

    def flow_element_details(self, element: dict[str, Any],
                             row: dict[str, Any] | MapApplication) -> dict[str, Any]:
        """A selected flow-chart node, as rows of what its evidence row states, by kind --
        an application's what its held object states (#1703); its code as its file's
        Content (#1577)."""
        if element["kind"] == "participant":
            return {"rows": [["Declared input", row["receiver"]],
                             ["Declared type", row["annotation"]],
                             ["Operations", row["operations"]],
                             ["Evidence", "Grouped by the same formal input in this function; "
                                          "not a runtime identity claim"]]}
        if element["kind"] in ("activity", "support_activity"):
            return {"rows": [["Activity", element["label"]],
                             ["Operation", row.get("target_identity")],
                             ["Declared description", row.get("target_label")],
                             ["Object evidence", element.get("owner_keys")],
                             ["Caller", row.get("dotted_identity")],
                             ["Call site", self._source_code("Call site", row)],
                             ["File", row.get("relative_path")], ["Line", row.get("source_line")],
                             ["Column", row.get("source_column")],
                             ["Resolution", row.get("resolution")],
                             ["Coverage", row.get("coverage_status")],
                             ["Inspect", "Double-click to follow this operation; right-click to "
                                         "open its call site"]]}
        if element["kind"] == "activity_entry":
            return {"rows": [["Reading", row["reading"]],
                             ["Implementation nodes", row["implementation_nodes"]],
                             ["Indexed failure transitions", len(row["failure_edges"])],
                             ["Inspect", "Double-click for the full indexed function control "
                                         "flow, including failures"]]}
        if element.get("declaration_kind"):
            return {"rows": [["Declaration", element["declaration_kind"]],
                             ["Name", element["label"]], ["Description", row.get("description")],
                             ["Binding", "Source-proved input handler" if not element["role"] else
                                         "No indexed declaration-to-implementation binding"],
                             ["Evidence", "Declaration order does not establish execution order"]]}
        if isinstance(row, MapApplication):
            # An application (#1703): what its held object states.
            return {"rows": [["Application / entry", row.repository_key]]}
        if element["kind"] == "flow":
            return {"rows": [["Application / entry", element.get("label")],
                             ["Entry", row.get("entry_identity")],
                             ["Repository", row.get("entry_repository_key")]]}
        if element["kind"] == "boundary" and "coverage_status" not in row:
            return {"rows": [["Boundary", element["label"]], ["Resolution", row.get("resolution")]]}
        return {"rows": [["Code", self._source_code("Code", row)], ["Kind", row.get("kind")],
                         ["Function", row.get("dotted_identity")],
                         ["Repository", row.get("repository_key")],
                         ["File", row.get("relative_path")], ["Line", row.get("source_line")],
                         ["Column", row.get("source_column")], ["End line", row.get("end_line")],
                         ["End column", row.get("end_column")],
                         ["Call target", row.get("target_identity")],
                         ["Resolution", row.get("resolution")],
                         ["Canonical owners", element.get("owner_keys")],
                         ["Target repository", row.get("target_repository_key")],
                         ["Coverage", row.get("coverage_status")],
                         ["Coverage limitations", row.get("coverage_reason")],
                         ["Evidence", "Static possible paths; exceptional destinations may be "
                                      "conservative"]]}

    # -- the schema's ER screen (#1426) ------------------------------------------------

    @staticmethod
    def table_rows(columns: Any, keyed: frozenset[str]) -> list[dict[str, Any]]:
        """An opened table's column rows where no lineage is drawn: each of its
        published columns, in its order, with whether it is in its primary key
        (``keyed``, the table's own answer)."""
        return [{"name": one.name, "type": one.type, "nullable": one.nullable,
                 "primary_key": one.name in keyed}
                for one in sorted(columns, key=lambda one: one.ordinal)]

    def member_rows(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                    expanded: set[str], code: set[str], neighbours: set[str],
                    methods: set[str]) -> None:
        """A code object's members as its rows (#1461), in the read's order: the members
        a line names (#1560) -- a relationship map, not a class inventory -- and, once
        it is expanded, every public member the read lists (a private one only for a
        line, #1561). Every line that names a member ends at that member's row where it
        is drawn, at its object where it is not. A row of one of the ``methods`` the
        reading holds as map objects has its own circle (#1561): that method's immediate
        relations, pressed for the members in ``neighbours``. ``code`` are the drawn
        objects the reading holds as code objects."""
        named = {edge.get(end) for edge in edges for end in ("from_member", "to_member")}
        drawn: set[str] = set()
        for node in list(nodes):
            if node["id"] not in code:
                continue
            opened = node["id"] in expanded
            for ordinal, member in enumerate(node.get("members") or [], start=1):
                if member["id"] not in named and not (opened and member["is_public"]):
                    continue
                nodes.append({"id": member["id"], "kind": "column", "role": "member",
                              "parent": node["id"], "label": member["name"],
                              "member_kind": member["member_kind"], "ordinal": ordinal})
                drawn.add(member["id"])
                if not opened:
                    self.connected_rows.add(member["id"])
                if member["id"] not in methods:
                    continue
                # The row's own action (#1646); the Console's map box draws it alone,
                # no pill round it (the user, 2026-11-22).
                nodes[-1]["actions"] = [self._action(
                    member["id"], "neighbours", "toggle_immediate_relations", 0,
                    member["id"] in neighbours)]
        self.drawn_ids |= drawn
        for edge in edges:
            for end, member in (("source", "from_member"), ("target", "to_member")):
                if edge.get(member) in drawn:
                    edge[end] = edge[member]

    def consolidate_lines(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                          expanded: set[str]) -> None:
        """Repeated lines drawn as one (#1719): where a line's two boxes are drawn and either
        is collapsed (not ``expanded``), the lines from one box to the other are one line
        between the two boxes, through a pill stating how many connections it stands for;
        with both boxes expanded, each is drawn. Only the drawing changes: the
        relationships it stands for are the map's as held. A relationship's pill (#1477) and
        its two halves are its one line."""
        boxes = {node["id"] for node in nodes if not node.get("parent") and node.get("expandable")}
        # A line may end at a box's row: its box is the row's.
        owner = {node["id"]: node["parent"] for node in nodes if node.get("parent") in boxes}
        halves = {half: pill for pill in self.pills.values() for half in pill.half_ids}
        # Each drawn line once, as (its ends, its edges, its pill): a pill's halves one line.
        lines: list[tuple[tuple[str, str], list[dict[str, Any]], str | None]] = []
        seen: set[str] = set()
        for edge in edges:
            pill = halves.get(edge["id"])
            if pill is not None:
                if pill.id in seen:
                    continue
                seen.add(pill.id)
                whole = [one for one in edges if one["id"] in pill.half_ids]
                ends = (pill.line["source"], pill.line["target"])
            else:
                whole, ends = [edge], (edge["source"], edge["target"])
            lines.append(((owner.get(ends[0], ends[0]), owner.get(ends[1], ends[1])), whole,
                          pill.id if pill is not None else None))
        groups: dict[tuple[str, str], list[tuple[list[dict[str, Any]], str | None]]] = {}
        for ends, whole, pill_id in lines:
            if ends[0] != ends[1] and set(ends) <= boxes and not set(ends) <= expanded:
                groups.setdefault(ends, []).append((whole, pill_id))
        folded = {(source, target): group for (source, target), group in groups.items()
                  if len(group) > 1}
        if not folded:
            return
        gone_edges = {id(edge) for group in folded.values() for whole, _ in group for edge in whole}
        gone_pills = {pill_id for group in folded.values() for _, pill_id in group if pill_id}
        kept = [edge for edge in edges if id(edge) not in gone_edges]
        nodes[:] = [node for node in nodes if node["id"] not in gone_pills]
        for pill_id in gone_pills:
            del self.pills[pill_id]
        for (source, target), group in folded.items():
            line = {"id": f"lines:{source}>{target}", "kind": group[0][0][0]["kind"],
                    "source": source, "target": target}
            # The pill states the count only: it stands for no one held relationship.
            pill = RelationshipPill(line, (), str(len(group)), changes_data=False)
            nodes.append(pill.node(RelationshipPill.container(source, target, {
                node["id"]: node.get("parent") for node in nodes})))
            kept.extend(pill.halves())
            self.drawn_ids |= {line["id"], pill.id, *pill.half_ids}
        edges[:] = kept

    # -- the code index's structure (#1773) --------------------------------------------

    #: Each structural kind's icon, from the icon vocabulary; any other symbol kind is code.
    _STRUCTURE_ICONS: ClassVar[dict[str, str]] = {
        "repository": "repository", "package": "folder", "module": "module", "class": "class",
        "function": "function", "method": "method", "variable": "variable"}

    def structure(self, shown: list[tuple[Any, str | None]], opened: set[str],
                  dependencies: list[Any],
                  evaluations: dict[str, dict[str, int]] | None = None,
                  titles: dict[str, str] | None = None,
                  states: dict[str, set[str]] | None = None,
                  ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The code index's structure as boxes and their dependencies (#1773).

        ``shown``: each structural object drawn -- its held container and the open
        container it is drawn inside, None at the estate. Every one is a box titled by its
        own name, its path on hover; one that holds anything has the Expand/Collapse
        control, which opens it to show its children inside it (``opened``).
        ``dependencies``: the held StructureDependency relationships between the drawn
        objects, one per kind; each pair of objects is one line through a pill stating its
        counts by kind -- the distinct kinds preserved, the relationships the index holds,
        never more.
        ``evaluations`` (Phase 5): each drawn object's canonical claims, counted by outcome --
        the claims it holds while collapsed, its own while open -- drawn as the box's
        evaluation bar (#1633); governance only, never what is drawn or where.
        ``states`` (#1887): the objects each kind of control is pressed for, as the reading
        states them -- every box has a database box's controls that hide or restore the
        lines of what it holds (``links``) and its own lines (``relations``), each on its own.
        """
        titles = titles or {}
        states = states or {}
        hidden, unrelated = states.get("links", set()), states.get("relations", set())
        nodes: list[dict[str, Any]] = []
        for held, parent in shown:
            is_open = held.node_id in opened
            # Drawn inside the box of the open container holding it: an open container is
            # one box -- its header, its control -- with its children's boxes inside it.
            inside = parent
            nodes.append({
                "id": held.node_id, "kind": "code", "role": held.kind, "label": held.label,
                # An application's entry point (#1826) titled by the inputs it implements.
                "title": titles.get(held.node_id, held.label),
                "object_type": self._STRUCTURE_ICONS.get(held.kind, "code"),
                "hint": held.dotted_identity or held.relative_path or held.label,
                "expandable": True, "expanded": is_open,
                **({"parent": inside} if inside else {}),
                **({"evaluation": dict(evaluations[held.node_id])}
                   if evaluations and evaluations.get(held.node_id) else {}),
                "actions": ([self._action(held.node_id, "toggle", "toggle_area_objects", 0,
                                          is_open, expanded=is_open)] if held.opens else []) + [
                    self._action(held.node_id, "links", "hide_connections", 1,
                                 held.node_id not in hidden, hidden=held.node_id in hidden),
                    self._action(held.node_id, "relations", "hide_relationships", 2,
                                 held.node_id not in unrelated,
                                 hidden=held.node_id in unrelated)]})
            self.drawn_ids.add(held.node_id)
        counts: dict[tuple[str, str], dict[str, int]] = {}
        for dependency in dependencies:
            pair = (dependency.source_node_id, dependency.target_node_id)
            counts.setdefault(pair, {})[dependency.edge_kind] = dependency.relationship_count
        edges: list[dict[str, Any]] = []
        parent_of = {held.node_id: parent for held, parent in shown}
        for (source, target), kinds in sorted(counts.items()):
            line = {"id": f"dep:{source}>{target}", "kind": "link", "source": source,
                    "target": target}
            label = " · ".join(f"{count} {kind}" for kind, count
                               in sorted(kinds.items(), key=lambda one: (-one[1], one[0])))
            # The pill states the counts only: it stands for the relationships of its pair --
            # drawn inside the innermost open container holding both (#1826).
            pill = RelationshipPill(line, ("structure", source, target), label, changes_data=False)
            nodes.append(pill.node(RelationshipPill.container(source, target, parent_of)))
            edges.extend(pill.halves())
            # The pill and its two half lines each stand for the pair: any of them selects it.
            for drawn in (pill.id, *pill.half_ids):
                self.structure_pills[drawn] = (source, target)
            self.drawn_ids |= {line["id"], pill.id, *pill.half_ids}
        return nodes, edges

    #: How many of a dependency's relationships its details list; its count is always whole.
    EVIDENCE_SHOWN: ClassVar[int] = 200

    def test_code_action(self, shown: bool) -> dict[str, Any]:
        """The whole view's test-code toggle (#1773): the index's own classification, drawn or
        not -- pressed while drawn -- as the command that turns it the other way."""
        return {"role": {"act": _HIDE if shown else _SHOW, "on": "test_code"},
                "command": {"command": "focus", "focus": {**self.focus, "include_tests": not shown}}}

    @staticmethod
    def structure_details(held: Any, claims: list[dict[str, Any]] | None = None,
                          application: list[dict[str, Any]] | None = None,
                          capabilities: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """A selected structural object (#1773), as rows of what the index states: what it is,
        where, what it holds, and its relationships -- resolved and not, an unresolved one
        only ever counted (its absence from the map is not proof of no dependency). Then
        (Phase 5) the application built from it, as its registration describes it, and the
        canonical claims it holds with their outcomes -- information about the object, never
        what the map draws."""
        rows: list[list[Any]] = [["Kind", held.kind], ["Name", held.label]]
        if held.repository_key:
            rows.append(["Repository", held.repository_key])
        if held.relative_path:
            rows.append(["Path", held.relative_path])
        if held.dotted_identity:
            rows.append(["Identity", held.dotted_identity])
        rows += [["Children", held.child_count], ["Symbols beneath", held.symbol_count],
                 ["Relationships resolved", held.resolved_count],
                 ["Relationships unresolved", held.unresolved_count]]
        rows += MapPresentation._application_rows(application or [], capabilities or [])
        rows += MapPresentation._claim_rows(claims or [])
        return {"rows": rows}

    #: An application's descriptive rows (Phase 5): each kind's heading, in the read's order.
    _APPLICATION_KINDS: ClassVar[tuple[tuple[str, str], ...]] = (
        ("operation", "Operations"), ("installation", "Installations"),
        ("workflow", "Workflows"), ("ai_task", "AI tasks"))

    @staticmethod
    def _application_rows(items: list[dict[str, Any]],
                          capabilities: list[dict[str, Any]]) -> list[list[Any]]:
        """The application a repository is built from, as rows: its registration, then each
        kind of what it offers -- how many, and each by name with its description and detail."""
        registration = next((one for one in items if one["item_kind"] == "application"), None)
        if registration is None:
            return []
        rows: list[list[Any]] = [["Application", registration["name"]]]
        if registration.get("detail"):
            rows.append(["Label", registration["detail"]])
        if registration.get("description"):
            rows.append(["Description", registration["description"]])
        listed = [(heading, [one for one in items if one["item_kind"] == kind])
                  for kind, heading in MapPresentation._APPLICATION_KINDS]
        listed.insert(1, ("Capabilities", [
            {"name": one["capability_key"], "description": one.get("description"),
             "detail": one.get("access")} for one in capabilities]))
        for heading, members in listed:
            rows.append([heading, len(members)])
            for one in members:
                text = " — ".join(str(part) for part in (one.get("description"), one.get("detail"))
                                  if part)
                rows.append([f"  {one['name']}", text])
        return rows

    @staticmethod
    def _claim_rows(claims: list[dict[str, Any]]) -> list[list[Any]]:
        """The canonical claims an object holds (Phase 5), as rows: how many by outcome, then
        each claim -- its outcome, what it claims, why, and where its owner is."""
        if not claims:
            return []
        counts: dict[str, int] = {}
        for claim in claims:
            counts[claim["outcome"]] = counts.get(claim["outcome"], 0) + 1
        rows: list[list[Any]] = [["Governance", " · ".join(
            f"{count} {outcome}" for outcome, count in sorted(counts.items()))]]
        for claim in claims:
            rows.append([f"  {claim['outcome']}: {claim['object_key']}",
                         "\n".join(str(part) for part in (claim.get("responsibility"),
                                                         claim.get("outcome_reason"),
                                                         claim.get("owner")) if part)])
        return rows

    @staticmethod
    def estate_details(unindexed: list[dict[str, Any]],
                       unresolved: list[dict[str, Any]]) -> dict[str, Any] | None:
        """The estate's governance deficiencies (Phase 5), shown while nothing is selected:
        the canonical claims whose owner the index does not hold, and the applications whose
        recorded repository it does not hold -- reported, never drawn as objects."""
        rows: list[list[Any]] = []
        if unindexed:
            rows.append(["Claims whose owner is not indexed", len(unindexed)])
            rows += [[f"  {one['outcome']}: {one['object_key']}",
                      "\n".join(str(part) for part in (one.get("responsibility"), one.get("owner"))
                                if part)] for one in unindexed]
        if unresolved:
            rows.append(["Applications whose repository is not indexed", len(unresolved)])
            rows += [[f"  {one['name']}", one.get("detail") or "no repository recorded"]
                     for one in unresolved]
        return {"rows": rows} if rows else None

    @staticmethod
    def structure_evidence(source: str, target: str, names: dict[str, str],
                           evidence: list[dict[str, Any]]) -> dict[str, Any]:
        """A selected dependency (#1773): its two ends, and each relationship it counts --
        its kind, its source and target as the index names them, and where it is written."""
        rows: list[list[Any]] = [["Source", names.get(source, source)],
                                 ["Target", names.get(target, target)],
                                 ["Relationships", len(evidence)]]
        if len(evidence) > MapPresentation.EVIDENCE_SHOWN:
            rows.append(["Shown", f"the first {MapPresentation.EVIDENCE_SHOWN}"])
        for at, one in enumerate(evidence[:MapPresentation.EVIDENCE_SHOWN], start=1):
            rows.append([f"{at}. {one['edge_kind']}",
                         f"{one['source_identity']} → {one['target_identity']}\n"
                         f"{one['repository_key']}/{one['relative_path']}:{one['source_line']}"])
        return {"rows": rows}

    @staticmethod
    def relationship_details(edge: dict[str, Any], facts: dict[str, Any] | None,
                             nodes: list[dict[str, Any]]) -> dict[str, Any]:
        """A selected object-to-object line, as rows: its kind and ends, and a foreign
        key's constraint and columns as the key states them (``facts``)."""
        names = {node["id"]: node.get("label", node["id"]) for node in nodes}
        rows = [["Relationship", edge["kind"]],
                ["Source", names.get(edge["source"], edge["source"])],
                ["Target", names.get(edge["target"], edge["target"])]]
        if facts is not None:
            rows.extend([["Constraint", facts["constraint"]],
                         ["Columns", ", ".join(facts["columns"])],
                         ["Referenced columns", ", ".join(facts["referenced_columns"])]])
        return {"rows": rows}

    @staticmethod
    def drop_objects(nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                     hidden: set[str]) -> None:
        """Take out the ``hidden`` objects (#1426): with them their rows, every line with
        an end among them, and every transform that lost a line."""
        if not hidden:
            return
        nodes[:] = [node for node in nodes
                    if node["id"] not in hidden and node.get("parent") not in hidden]
        transforms = {node["id"] for node in nodes if node.get("kind") == "transform"}
        gone = set(hidden)
        while True:
            kept = {node["id"] for node in nodes}
            lost = [edge for edge in edges
                    if edge["source"] not in kept or edge["target"] not in kept]
            if not lost:
                break
            edges[:] = [edge for edge in edges if edge not in lost]
            # A transform with a line gone shows a derivation it no longer completes.
            broken = {end for edge in lost for end in (edge["source"], edge["target"])
                      if end in transforms and end not in gone}
            gone |= broken
            nodes[:] = [node for node in nodes if node["id"] not in broken]

    def drop_unrevealed_lines(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                              revealed: set[str], pressed: set[str]) -> None:
        """Take out every line of an object shown only for a pressed circle (#1561, first
        order only) but the lines to what was pressed: a line stays where no end's object
        is ``revealed``, or where an end -- an object or a member row -- or an end's
        object is ``pressed``. A line through a relationship pill (#1477) is its whole
        line's; a pill whose line goes goes with it."""
        if not revealed:
            return
        owner = {node["id"]: node.get("parent") or node["id"] for node in nodes}

        def ends(edge: dict[str, Any]) -> set[str]:
            """A line's ends -- through a pill, its whole line's -- and their objects."""
            whole = next((self.pills[one].line for one in (edge["source"], edge["target"])
                          if one in self.pills), edge)
            drawn = {whole["source"], whole["target"]}
            return drawn | {owner.get(end, end) for end in drawn}

        edges[:] = [edge for edge in edges
                    if not ends(edge) & revealed or ends(edge) & pressed]
        gone = {pill for pill in self.pills
                if not any(pill in (edge["source"], edge["target"]) for edge in edges)}
        nodes[:] = [node for node in nodes if node["id"] not in gone]

    def drop_unconnected_members(self, nodes: list[dict[str, Any]],
                                 edges: list[dict[str, Any]]) -> set[str]:
        """Take out each member row drawn only for its lines (#1560) once none of its
        lines is drawn -- an object or a line the Map Options hide took them -- with the
        row's own circle (#1561). Returns the rows and circles taken out."""
        ends = {end for edge in edges for end in (edge["source"], edge["target"])}
        rows = {row for row in self.connected_rows if row not in ends}
        gone = rows | {action["id"] for node in nodes if node["id"] in rows
                       for action in node.get("actions") or []}
        nodes[:] = [node for node in nodes if node["id"] not in gone]
        self.drawn_ids -= gone
        self.connected_rows -= rows
        return gone

    @staticmethod
    def drop_hidden_lines(nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                          hidden: set[str], unrelated: set[str],
                          held: set[str] | None = None) -> None:
        """Take out the hidden lines (#1426), each kind on its own: a header line
        (object to object) of an object whose relationships are hidden (``unrelated``),
        and a column line (with a row or transform at an end) of an object whose
        connections are hidden (``hidden``). The objects, their rows and every other
        line stay.

        ``held`` (#1887): the objects drawn inside another object -- a box held in a
        container -- which own their lines as any object does, never a row of their
        container's. A line of one is its own header line, hidden with its relationships,
        and is one of the connections of every object holding it, hidden with theirs."""
        if not hidden and not unrelated:
            return
        held = held or set()
        parent = {node["id"]: node.get("parent") for node in nodes}
        owner = {node["id"]: node["id"] if node["id"] in held else node.get("parent") or node["id"]
                 for node in nodes}
        objects = {node["id"] for node in nodes
                   if (not node.get("parent") or node["id"] in held)
                   and node.get("kind") != "transform"}

        def holders(node_id: str) -> set[str]:
            """The objects holding a held object, innermost first: its connections' owners."""
            found: set[str] = set()
            while node_id in held and parent.get(node_id):
                node_id = str(parent[node_id])
                found.add(node_id)
            return found

        # A relationship pill (#1477) stands on its object-to-object line: both its
        # halves are that line, and hide with its objects' relationships.
        pills = {node["id"]: node["relationship"] for node in nodes if node.get("relationship")}
        ends = {pill: [edge for edge in edges if pill in (edge["source"], edge["target"])]
                for pill in pills}
        beyond = {pill: {owner.get(end, end) for edge in lines
                         for end in (edge["source"], edge["target"]) if end != pill}
                  for pill, lines in ends.items()}

        def shown(edge: dict[str, Any]) -> bool:
            """Whether a line stays: no end's object hides lines of its kind."""
            pill = next((one for one in (edge["source"], edge["target"]) if one in pills), None)
            if pill is not None:
                return not (beyond[pill] & unrelated
                            or any(holders(end) & hidden for end in beyond[pill]))
            header_line = edge["source"] in objects and edge["target"] in objects
            ends = (edge["source"], edge["target"])
            if header_line and any(holders(end) & hidden for end in ends):
                return False
            off = unrelated if header_line else hidden
            return (owner.get(edge["source"], edge["source"]) not in off
                    and owner.get(edge["target"], edge["target"]) not in off)

        edges[:] = [edge for edge in edges if shown(edge)]
        # A pill whose line is hidden goes with it.
        gone = {pill for pill in pills
                if not any(pill in (edge["source"], edge["target"]) for edge in edges)}
        nodes[:] = [node for node in nodes if node["id"] not in gone]

    # -- a column's focused lineage (#1426) ---------------------------------------------

    def focus_rows(self, boxes: list[dict[str, Any]], read: dict[str, Any],
                   known: dict[str, dict[str, Any]],
                   ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]],
                              dict[str, dict[str, Any]]]:
        """The focused lineage's boxes, column rows and transforms (#1426): each object
        holding a participating column a box of its name and those columns only, each
        column's type and keys as the reading resolved them through their owners
        (``known``), each transform as its retained member states it. Returns the nodes,
        the column rows and the transforms; the Console's map box draws each box."""
        nodes: list[dict[str, Any]] = []
        for box in boxes:
            # The box states its title and type; the Console's map box draws it (#1646):
            # its own name, its qualified name on hover (#1654).
            node = {**box, "expandable": True,
                    "object_type": box["identity"]["object_type"], "actions": []}
            self._title(node, str(box["identity"].get("name") or box["label"]), str(box["label"]))
            nodes.append(node)
        columns: dict[str, dict[str, Any]] = {}
        transforms: dict[str, dict[str, Any]] = {}
        for one in read.get("nodes") or []:
            reach = {"depth": one["depth"], "upstream": one["upstream"],
                     "downstream": one["downstream"],
                     "owner": f"{one['schema']}.{one['object']}"}
            # A row is what the reading resolved as one (``known``): a column, or a
            # routine's parameter row (#1479); every other member is drawn as a node.
            if one["id"] not in known:
                # The retained member (#1491 Q6): its role is its published mode.
                member = self.map.member(one["id"])
                transforms[one["id"]] = {
                    "id": one["id"], "kind": "transform", "role": member.mode,
                    "label": (self.transform_label(member.mode, member.expression, member.name)
                              if member.member_kind == "transform" else
                              f"{member.name} · {member.mode}"
                              if member.member_kind == "statement" and member.mode
                              else member.name),
                    "expression": member.expression, **reach}
                continue
            column = known[one["id"]]
            columns[one["id"]] = {
                "id": one["id"], "kind": "column", "parent": one["object_id"],
                "label": one["name"], "column": one["name"],
                "data_type": column["data_type"], "ordinal": one["ordinal"],
                **self._key_flags(one["name"], column["keys"]), **reach}
        return nodes, columns, transforms

    # -- relationship pills (#1477) ----------------------------------------------------

    def relationship_pills(self, nodes: list[dict[str, Any]],
                           edges: list[dict[str, Any]]) -> None:
        """Draw each relationship line of a procedure or function through a pill (#1477):
        the transform node, inline between its two objects, labelled with what the
        relationship does -- its own operations (#1491). The line is replaced by its
        two halves through the pill. Only object-to-object lines between drawn
        database or code objects: column lines are untouched."""
        self.pills = {}
        drawn = {node["id"]: node for node in nodes if not node.get("parent")
                 and node.get("kind") != "transform"}
        # A line may end at a panel's row -- a Python member's (#1461): its object is
        # the panel holding it.
        holder = {node["id"]: node["parent"] for node in nodes if node.get("parent") in drawn}
        kept: list[dict[str, Any]] = []
        for edge in edges:
            edge.pop("statements", None)
            ends = (drawn.get(holder.get(edge["source"], edge["source"])),
                    drawn.get(holder.get(edge["target"], edge["target"])))
            held = self.map.relationship((IndexReference.KIND, str(edge["id"])))
            # Column lines (a derivation, a key between columns) are never a relationship's.
            if (held is None or edge.get("kind") in _COLUMN_LINE_KINDS or None in ends
                    or not any(self._routine(one["id"]) for one in ends)):
                kept.append(edge)
                continue
            created = str(ends[1].get("kind") or "")
            label = (" · ".join(self._operation_label(one, created) for one in held.operations)
                     or self._operation_label(_PILL_KIND_LABELS.get(edge["kind"], edge["kind"])))
            pill = RelationshipPill(edge, held.identity, label, held.changes_data)
            nodes.append(pill.node(RelationshipPill.container(ends[0]["id"], ends[1]["id"], {
                node["id"]: node.get("parent") for node in nodes})))
            kept.extend(pill.halves())
            self.pills[pill.id] = pill
            self.drawn_ids |= {pill.id, *pill.half_ids}
        edges[:] = kept

    @property
    def pill_lines(self) -> dict[str, str]:
        """Each half line of a drawn pill to the pill it is -- each pill's own answer."""
        return {half: pill.id for pill in self.pills.values() for half in pill.half_ids}

    @staticmethod
    def _title(node: dict[str, Any], title: str, qualified: str) -> None:
        """A box titled by its object's own name, its qualified name on hover (#1654): the
        rollover the box's title shows -- the qualified name first, then any hint the box
        already has."""
        node["title"] = title
        if qualified and qualified != title:
            hint = str(node.get("hint") or "")
            node["hint"] = f"{qualified}\n{hint}" if hint else qualified

    def _routine(self, node_id: str) -> bool:
        """Whether a relationship's drawn end is a routine (#1489): its held mapped
        object's own answer; an end naming no held object (an external table) is none."""
        return self.map.holds_object(node_id) and self.map.object_named(node_id).is_routine

    def pill_details(self, nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
        """A selected pill's relationship and the statements responsible for it (#1477),
        as the relationship states them; None when no pill is selected."""
        selected = self.map.selected or ""
        pill = self.pills.get(selected)
        if pill is None:
            return None
        edge = pill.line
        statements = self.map.relationship(pill.relationship).details()["statements"]
        names = {node["id"]: node.get("label", node["id"]) for node in nodes}
        label = next((node["label"] for node in nodes if node["id"] == selected), "")
        rows = [["Relationship", label],
                ["Source", names.get(edge["source"], edge["source"])],
                ["Target", names.get(edge["target"], edge["target"])]]
        created = next((str(node.get("kind") or "") for node in nodes
                        if node["id"] == edge["target"]), "")
        for one in statements:
            # Its operation in its name, and its text as Content in the language its
            # provider read it in (#1577).
            name = (f"Statement {one['path']} · line {one.get('line') or '?'} · "
                    f"{self._operation_label(one.get('operation') or one['statement'], created)}")
            rows.append([name, self._code(name, one.get("text"), one.get("language"))])
        if not statements:
            rows.append(["Statements", "none published for this relationship"])
        return {"rows": rows}

    # -- column lineage on the schema projection (#1426) -------------------------------

    def column_lineage(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                       expanded: set[str], identities: dict[str, tuple[str, str, str]],
                       read: dict[str, Any], columns_known: dict[str, dict[str, Any]],
                       detail: bool, owners: dict[tuple[str, str, str], str],
                       routines: set[str], external: dict[tuple[str, str], str],
                       traverse: Callable[..., list[tuple[tuple[str, ...],
                                                          tuple[Derivation, ...]]]],
                       rows: dict[str, Any],
                       pairs: dict[tuple[str, int], tuple[MapRelationship, ...]],
                       ) -> dict[str, Any]:
        """Draw the expanded tables' and views' column rows, and the lines that reach
        them, from the reading's lineage ``read`` and the facts it resolved: each
        column's type and keys through their owners (``columns_known``), the drawn
        object of each database identity (``owners``), the opened objects whose
        members are parameters (``routines``), the drawn element of each table
        outside the schema (``external``), and the held column pairs of each opened
        table's keys (``pairs``, #1716). Returns what was drawn: ``columns``,
        ``transforms``, ``lines``, ``display`` (each column to where it is drawn),
        ``used`` and ``names``.

        Each #1425 derivation path the reading's ``traverse`` finds is drawn when either
        end is expanded; each end attaches to its row, or to its object's box when that
        object is collapsed. Level 1 (column flow) hides the transforms between, level 2
        (``detail``) draws them, and a transform inside a collapsed object stays hidden.
        Foreign keys are drawn per column pair the same way.
        """
        owner_of = {identity: element_id for element_id, identity in identities.items()}
        columns: dict[str, dict[str, Any]] = {}
        display: dict[str, str] = {}
        # The row each held column is drawn as (#1678): a column is its map object, and a
        # relationship's ends are the map's to resolve -- this says only where each is drawn.
        row_of: dict[Any, str] = {}
        names: dict[str, str] = {}
        for column in read.get("columns") or []:
            owner = owner_of.get((column["schema"], column["name"], column["object_type"]))
            if owner is None:
                continue
            if self.map.holds_object(column["id"]):
                row_of[self.map.object_named(column["id"]).map_identity] = column["id"]
            names[column["id"]] = f"{column['schema']}.{column['name']}.{column['column']}"
            display[column["id"]] = column["id"] if owner in expanded else owner
            if owner not in expanded:
                continue
            known = columns_known[column["id"]]
            columns[column["id"]] = {
                "id": column["id"], "kind": "column", "parent": owner,
                "label": column["column"],
                "column": column["column"], "data_type": known["data_type"],
                "type_category": data_type_category(known["data_type"]),
                "ordinal": column["ordinal"],
                **({"mode": column["mode"]} if column.get("mode") else {}),
                # A column of a function's returned result (#1481): no parameter.
                **({"member_kind": _RETURN} if column.get("member_kind") == _RETURN else {}),
                **self._key_flags(column["column"], known["keys"]),
            }
        groups = self.parameter_groups(columns, routines)
        # Each transform is the retained member the read stated (#1491 Q6): its role is
        # its published mode, its key its name, its expression its own.
        members = {one["id"]: self.map.member(one["id"]) for one in read.get("transforms") or []}
        transforms = {
            node: {
                "id": node, "kind": "transform", "role": member.mode,
                "label": self.transform_label(member.mode, member.expression, member.name),
                "expression": member.expression, "key": member.name,
                "owner": member.owner.label,
                "within": owners.get((member.owner.schema, member.owner.name,
                                      member.owner.object_type)),
            } for node, member in members.items()
        }
        shown = {key for key, one in transforms.items()
                 if detail and (one["within"] is None or one["within"] in expanded)
                 and self.transforms_anything(members[key].mode, members[key].expression)}
        lines = self.derivation_edges(traverse(read, display, columns, transforms),
                                      display, shown)
        lines.update(self._foreign_key_edges(edges, rows, identities, expanded, display,
                                             row_of, external, pairs))
        used = {end for edge in lines.values() for end in (edge["from"], edge["to"])}
        drawn_transforms = [{k: v for k, v in one.items() if k != "within"}
                            for key, one in transforms.items() if key in shown and key in used]
        nodes.extend(groups)
        nodes.extend(columns.values())
        nodes.extend(drawn_transforms)
        edges.extend(lines.values())
        names.update({one["id"]: one["expression"] for one in drawn_transforms})
        self.drawn_ids |= (set(columns) | {one["id"] for one in drawn_transforms}
                           | set(lines) | {one["id"] for one in groups})
        self.column_rows = set(columns)
        return {"columns": columns, "transforms": transforms, "lines": lines,
                "display": display, "used": used, "names": names}

    def parameter_groups(self, columns: dict[str, dict[str, Any]],
                         routines: set[str]) -> list[dict[str, Any]]:
        """An opened function's rows in their groups (#1426): its inputs under an Inputs
        heading at the top, then its outputs under an Outputs heading.

        The group is the parameter's mode (``parameter_role``), never its name or type.
        Each function's rows are numbered in that order, in their call order within a
        group; a group with no parameters has no heading. Returns the heading rows; the
        parameter rows are renumbered in place.

        An INOUT parameter is in both groups (#1451): its own row under Inputs keeps its
        identity and its lines; under Outputs it is a display row (``outputs:<member>``)
        standing for that parameter -- a presentation identifier, never a second
        parameter. A heading stands for its function. ``routines`` are the opened
        objects whose members are parameters, as the reading knows them.
        """
        headings: list[dict[str, Any]] = []
        for owner in sorted(routines):
            held = sorted((one for one in columns.values() if one["parent"] == owner),
                          key=lambda one: one["ordinal"])
            ordinal = 0
            placed: set[str] = set()
            for prefix, label, roles in _PARAMETER_GROUPS:
                # A return member is a column of the function's result (#1481): an
                # output, never a parameter with a mode.
                members = [one for one in held
                           if (_OUTPUT_ROLE if one.get("member_kind") == _RETURN
                               else parameter_role(one.get("mode"))) in roles]
                if not members:
                    continue
                ordinal += 1
                headings.append({"id": f"{prefix}{owner}", "kind": "group", "parent": owner,
                                 "label": label, "ordinal": ordinal})
                self.stands_for[f"{prefix}{owner}"] = owner
                for one in members:
                    ordinal += 1
                    if one["id"] in placed:
                        headings.append({**one, "id": f"{prefix}{one['id']}",
                                         "member": one["id"], "ordinal": ordinal})
                        self.stands_for[f"{prefix}{one['id']}"] = one["id"]
                        continue
                    placed.add(one["id"])
                    one["ordinal"] = ordinal
        return headings

    def derivation_edges(self, paths: list[tuple[tuple[str, ...], tuple[Derivation, ...]]],
                         display: dict[str, str],
                         shown: set[str]) -> dict[str, dict[str, Any]]:
        """Each derivation path the reading traversed (#1491), drawn: its ends attach to
        their rows or their objects' boxes, its shown transforms stay, and the hidden
        ones are kept as what it runs through. An edge is named by the underlying pair
        it joins, so edges converging on one collapsed box stay distinct."""
        drawn: dict[str, dict[str, Any]] = {}
        for path, hops in paths:
            self._path_segments(drawn, path, hops, display, shown)
        return drawn

    def _path_segments(self, drawn: dict[str, dict[str, Any]], path: tuple[str, ...],
                       hops: tuple[Derivation, ...], display: dict[str, str],
                       shown: set[str]) -> None:
        """One derivation path's edges: between its two ends and the transforms shown on
        it. Two neighbours on the path keep their own derivation (and its evidence); a
        gap over hidden transforms is a column flow through them -- a drawn summary,
        never a relationship (#1491 Q2)."""
        kept = [at for at, node in enumerate(path)
                if at in (0, len(path) - 1) or node in shown]
        for first, second in zip(kept, kept[1:]):
            start, end = path[first], path[second]
            source, target = display.get(start, start), display.get(end, end)
            if source == target:
                continue
            if second == first + 1:
                hop = hops[first].details()
                self.lines[hops[first].reference_id] = hops[first].identity
                drawn.setdefault(hops[first].reference_id, {
                    "id": hops[first].reference_id, "kind": "derivation",
                    "reference_kind": hop["reference_kind"], "evidence": hop["evidence"],
                    "source": source, "target": target, "from": start, "to": end})
                continue
            edge_id = f"{_COLUMN_FLOW_EDGE}{start}:{end}"
            flow = drawn.setdefault(edge_id, {"id": edge_id, "kind": "derivation",
                                              "source": source, "target": target,
                                              "from": start, "to": end, "via": []})
            flow["via"] = sorted(set(flow["via"]) | set(path[first + 1:second]))
            known = self.flows.get(edge_id, ())
            self.flows[edge_id] = known + tuple(one for one in path[first:second + 1]
                                                if one not in known)

    def _foreign_key_edges(self, edges: list[dict[str, Any]], rows: dict[str, Any],
                           identities: dict[str, tuple[str, str, str]], expanded: set[str],
                           display: dict[str, str], row_of: dict[Any, str],
                           external: dict[tuple[str, str], str],
                           pairs: dict[tuple[str, int], tuple[MapRelationship, ...]],
                           ) -> dict[str, dict[str, Any]]:
        """A foreign key with an expanded end, drawn per column pair instead of per object
        (#1426): each pair the map's relationship (#1491) the reading holds (#1716,
        ``pairs``, by drawn table and key), its two ends the MapColumns the map resolves it
        to (#1678), each drawn at its column's row (``row_of``) or at its object's box when
        collapsed; both ends collapsed, the object-level key stays. ``external`` names the
        drawn element of each table outside the map's schema."""
        by_identity = {identity: element_id for element_id, identity in identities.items()}
        ends = {edge["id"] for edge in edges}
        drawn: dict[str, dict[str, Any]] = {}
        replaced: set[tuple[str, str]] = set()
        for source, row in rows.items():
            if row is None or source not in identities:
                continue
            for index, key in enumerate(row.foreign_keys):
                target = (by_identity.get((key.referenced_schema, key.referenced_table, "table"))
                          or external.get((key.referenced_schema, key.referenced_table)))
                if target is None or (source not in expanded and target not in expanded):
                    continue
                replaced |= {(source, target), (target, source)}
                for pair, held in enumerate(pairs.get((source, index), ())):
                    facts = held.details()
                    # Its ends are the map's MapColumns (#1678); drawn at their rows.
                    first, second = self.map.ends(held)
                    start = row_of.get(getattr(first, "map_identity", None), source)
                    end = row_of.get(getattr(second, "map_identity", None), target)
                    # The drawn id is how the pair is drawn here, never its identity (#1491 Q3).
                    edge_id = f"{_FK_COLUMN_EDGE}{source}:{key.name}:{index}:{pair}"
                    if edge_id in ends:
                        continue
                    self.lines[edge_id] = held.identity
                    drawn[edge_id] = {
                        "id": edge_id, "kind": "foreign_key",
                        "source": display.get(start, start), "target": display.get(end, end),
                        "from": start, "to": end, **facts}
        edges[:] = [edge for edge in edges if not (
            edge["kind"] == "foreign_key" and (edge["source"], edge["target"]) in replaced)]
        return drawn

    # -- details, as rows ----------------------------------------------------------------

    def lineage_details(self, read: dict[str, Any], drawn: dict[str, Any]) -> dict[str, Any]:
        """What is selected, as rows -- a column's and a transform's facts their members',
        a line's its own -- and how much of its lineage lies beyond the map
        (decision (e))."""
        selected = self.map.selected
        held = self.map.member(selected) if selected else None
        member = held.details() if held is not None else {}
        columns, transforms = drawn["columns"], drawn["transforms"]
        if selected in columns:
            column = columns[selected]
            rows: list[list[Any]] = [["Column", member["name"]], ["Type", column["data_type"]]]
            keys = [key.replace("_", " ") for key in _KEY_FLAGS if column.get(key)]
            if keys:
                rows.append(["Keys", ", ".join(keys)])
        elif selected in transforms:
            rows = [["Transform", member["name"]], ["Role", member["mode"]],
                    ["Expression", self._expression("Expression", selected)],
                    ["Object", member["object"]]]
        else:
            edge = drawn["lines"][selected]
            names = drawn["names"]
            relationship = (edge["kind"] if edge["kind"] == "foreign_key"
                            else edge.get("reference_kind") or "column flow")
            rows = [["Relationship", relationship],
                    ["Source", names.get(edge["from"], edge["from"])],
                    ["Target", names.get(edge["to"], edge["to"])]]
            if edge["kind"] == "foreign_key":
                rows.append(["Constraint", edge["constraint"]])
                return {"rows": rows}
            # Each transform it passes through, its expression its own Content (#1577).
            rows.extend(["Through", self._expression("Through", one)]
                        for one in edge.get("via") or () if one in transforms)
            rows.extend(self._evidence_rows(edge))
        reached_on_map = set(drawn["display"]) | drawn["used"]
        for direction in ("upstream", "downstream"):
            reached = read.get(direction) or []
            beyond = [one for one in reached
                      if one["member_kind"] == "column" and one["id"] not in reached_on_map]
            objects = {(one["schema"], one["name"]) for one in beyond}
            rows.append([direction.capitalize(),
                         f"{sum(1 for one in reached if one['id'] in reached_on_map)} on the map; "
                         f"{len(beyond)} columns in {len(objects)} objects beyond it"])
        return {"rows": rows}

    def focus_details(self, selected: str, columns: dict[str, dict[str, Any]],
                      transforms: dict[str, dict[str, Any]], edges: list[dict[str, Any]],
                      boxes: list[dict[str, Any]]) -> dict[str, Any]:
        """What is selected on the focused lineage, as rows: a transform or line states
        its full expression and evidence."""
        names = {**{key: f"{one['owner']}.{one['column']}" for key, one in columns.items()},
                 **{key: one["label"] for key, one in transforms.items()}}
        edge = next((e for e in edges if e["id"] == selected), None)
        held = self.map.member(selected)
        member = held.details() if held is not None else {}
        if selected in columns:
            column = columns[selected]
            rows: list[list[Any]] = [["Column", member["name"]], ["Type", column["data_type"]],
                                     ["Object", member["object"]], ["Depth", column["depth"]]]
        elif selected in transforms:
            one = transforms[selected]
            rows = [["Transform", one["label"]],
                    ["Expression", self._expression("Expression", selected)],
                    ["Object", member["object"]], ["Depth", one["depth"]]]
            for line in edges:
                if selected in (line["source"], line["target"]):
                    rows.extend(self._evidence_rows(line))
        elif edge is not None:
            rows = [["Relationship", edge.get("reference_kind") or edge["kind"]],
                    ["Source", names.get(edge["source"], edge["source"])],
                    ["Target", names.get(edge["target"], edge["target"])]]
            rows.extend(["Expression", self._expression("Expression", end)]
                        for end in (edge["source"], edge["target"]) if end in transforms)
            rows.extend(self._evidence_rows(edge))
        else:
            box = next((b for b in boxes if b["id"] == selected), {})
            rows = [["Object", box.get("label", selected)]]
        rows.append(["Lineage", f"{sum(1 for c in columns.values() if c['upstream'])} upstream, "
                                f"{sum(1 for c in columns.values() if c['downstream'])} downstream "
                                "columns in its lineage"])
        return {"rows": rows}
