"""The map of the code estate: one live object, three projections (#1119, #1120, #1304).

``ObjectMap`` is the first-class owner of a map's state: what it read, what is
in focus, how a press changes that focus, and the projection of the focused
screen. It is opened on one governed map subject and the subject decides which
readings it holds:

    inferred_architecture {installation}            -> the object and flow readings
    database_schema {connection, catalog, schema}   -> the schema projection

The object projection reads the estate's canonical-object claims, their
relationships, and where the latest inferred-architecture generation places
them. The flow projection (#1304) reads registered application entry points
and their indexed static control flow: statements, decisions, loop and exit
transitions, with coverage evidence. Calls drill into their indexed callee;
unresolved destinations remain explicit. Both are readings of the ONE
live object: ``focus(reading=...)`` switches which is active; the projection
says which it is and which the object holds. The schema projection draws one
database schema from the canonical database read
(``rey_lib.db.database_objects.DatabaseSchema``): the tables and columns stay
the database domain's objects; the map owns only how they are drawn, related
and focused.

A projection is semantic -- nodes, edges, the path back, the focused object's
details, and which node is selected with the connections it highlights. How it
is laid out and styled is the viewer's.

The map owns what an interaction means (#1099): a ``click`` selects a node; a
``double_click`` drills; a ``context_click`` (a right-click) on a claim opens
it. Only the last ever opens, and it answers the canonical identity of the File
the claim shows (#1218) and stops there: which application hosts that File is
the hosting application's own declaration, and how it is presented its
subject's; neither is the map's.
"""

from __future__ import annotations

import json

from typing import Any, Final

from rey_lib.db.database_objects import (
    DatabaseObjectListing, DatabaseSchema,
    DatabaseTable, data_type_category, parameter_role,
)
from rey_lib.errors.error_utils import AppError, ConfigError, DatabaseError
from rey_lib.inferred_architecture.map_objects import (
    BaseMapObject, MapFunction, MapProcedure, MapTable, MapViewObject,
)
from rey_lib.inferred_architecture.readings import (
    FLOW_PROJECTION, OBJECT_PROJECTION, SCHEMA_PROJECTION, ReadingCommon,
    _CLAIM_FILE_KIND, _CLAIM_FILE_ROOT, _COLUMN_FLOW, _DERIVATION_DETAIL, _EXTERNAL,
    _HEADER, _HIDDEN_LINES, _LINKS, _Mapped, _NO_COLUMN_KEYS, _RELATIONS, _TABLE,
    _column_type, _python_object, _transform_label, _transforms_anything,
)
from rey_lib.repository_map.index_object import (
    CODE_SYMBOL, IndexClass, IndexIdentity, IndexObject,
)
from rey_lib.repository_map.indexed_database_object import IndexedDatabaseObject

__all__ = ["CLAIM_NODE_TYPE", "FLOW_PROJECTION", "OBJECT_PROJECTION", "SCHEMA_PROJECTION",
           "ObjectMap"]

#: The node type a claim is governed as -- the record ``record`` answers.
CLAIM_NODE_TYPE: Final = "canonical_object"

#: The five reads the object projection is built from, in the order they are held.
_OBJECT_READS: Final = ("claims", "relationships", "placements", "areas", "area_links")
#: Governed application/command/operation inventory; CFG evidence is read on navigation.
_FLOW_READS: Final = ("flows", "flow_commands", "flow_operations", "flow_requests")

#: What each reading reads as where a map offers several (#1304, #1438): its tab.
_READING_LABELS: Final = {OBJECT_PROJECTION: "Object Map", FLOW_PROJECTION: "Flow Charts"}
#: A level-1 column flow (#1426): input column -> output column, its transforms hidden.
_COLUMN_FLOW_EDGE: Final = "column_flow:"
#: The +/- on a header row (#1426): a click shows or hides the object's columns.
_TOGGLE: Final = "toggle:"
#: The per-object visibility toggle for its immediate relations in this map.
_NEIGHBOURS: Final = "neighbours:"
#: Each focus list naming objects by their per-object state (#1488), and the
#: ``MapObjectState`` field an object it names holds: the focus keeps the list's
#: order and its names exactly as given; the object holds the state.
_OBJECT_STATE: Final = {"opened": "expanded", "hidden_connections": "connections_hidden",
                        "hidden_relationships": "relationships_hidden",
                        "shown_neighbours": "neighbours_shown"}
#: The live database extensions: an object of one of their index types is read
#: from its schema's live listing (#1488 C); every other indexed type is held as
#: its indexed reference.
_LIVE_EXTENSIONS: Final = (MapTable, MapViewObject, MapProcedure, MapFunction)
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
#: The pill a header's controls sit in (#1426): drawn only, never pressed.
_CONTROLS: Final = "controls:"
#: An ER box's own parts, never marked for a selection: its header and its controls.
_BOX_PARTS: Final = frozenset({"header", "toggle", "links", "relations", "neighbours", "controls", "group"})
#: One column pair of a foreign key drawn between rows or boxes (#1426).
_FK_COLUMN_EDGE: Final = "fk_column:"
#: The toolbar toggle that shows derivation detail (#1426, the user's ruling).
_DERIVATION_DETAIL_LABEL: Final = "Transforms"
#: How far a double-clicked column's lineage reaches (#1426): all of it -- no
#: depth (the user's ruling, 2026-11-18, replacing 3 graph edges).
_COLUMN_FOCUS_DEPTH: Final[int | None] = None
#: The members whose full lineage the AI may read from the map (#1429): what
#: #1425's derivation graph holds -- a column, a transform, a routine's parameter.
_LINEAGE_MEMBERS: Final = ("column", "transform", "parameter")

#: A relationship line's pill (#1477): its id is the line's, prefixed; its two
#: halves are the line's id with these suffixes.
_PILL: Final = "pill:"
_FROM_PILL: Final = ":to-pill"
_TO_PILL: Final = ":from-pill"
#: The role of a pill that is a relationship (a call, a read, a reference): drawn
#: without the transform's icon. A pill whose operations change data has none.
_RELATIONSHIP_PILL: Final = "relationship"
#: The operation a line with none published reads as: Python code invoking a
#: routine calls it; a routine's read selects.
_PILL_KIND_LABELS: Final = {"invoke": "call", "read": "select"}
#: The lines that are a column's, never an object's relationship (#1477).
_COLUMN_LINE_KINDS: Final = frozenset({"derivation", "foreign_key"})


def _operation_label(operation: str, created: str = "") -> str:
    """An operation as its pill shows it, upper-cased (``insert``: INSERT). An
    operation that creates also names the panel kind it creates -- ``create`` of
    a table panel reads as the operation and then the word table."""
    from rey_lib.db.postgres_references import CREATE_OPERATIONS

    word = operation.replace("_", " ").upper()
    return f"{word} {created.upper()}" if operation in CREATE_OPERATIONS and created else word


def _mark_holding_objects(nodes: list[dict[str, Any]], holding: set[str],
                          selected: str | None) -> None:
    """A column selection read at object level (#1426 design): the object holding
    the selected column is ``focus``, every other object holding a marked column
    ``first`` -- the map's own marks, which the panels show as their fill."""
    owner = next((node.get("parent") for node in nodes if node["id"] == selected), None)
    for node in nodes:
        if node["id"] in holding and not node.get("highlight"):
            node["highlight"] = ["focus"] if node["id"] == owner else ["first"]


def _line_columns(nodes: list[dict[str, Any]], edge: dict[str, Any] | None,
                  display: dict[str, str]) -> set[str]:
    """The drawn column rows a selected line joins (#1426): shown as selected columns.

    A foreign key's columns and a derivation's two columns, where each is drawn as a
    row; an end in a collapsed object, or a line that names no column, gives none.
    """
    if edge is None:
        return set()
    ends = {display.get(one, one) for one in (edge.get("from", edge["source"]),
                                              edge.get("to", edge["target"]))}
    return {node["id"] for node in nodes if node["id"] in ends and node.get("kind") == "column"}


def _evidence_rows(edge: dict[str, Any]) -> list[list[Any]]:
    """A derivation's evidence, one details row each."""
    return [["Evidence", f"{evidence['fact_source']} · {evidence['resolution']}"
                         f" · {evidence['evidence']}"]
            for evidence in edge.get("evidence") or []]
#: The node kinds drawn as a table's or view's box (decision (d)); any other drawn
#: database object is a code object. Whether a box opens is its type's own answer
#: (``_members_of``), not this.
_OPENABLE: Final = frozenset({"table", "view"})


def _members_of(object_type: str | None) -> str | None:
    """What a database object of this type contains -- ``columns`` or ``parameters`` --
    as its type declares it (DatabaseObject.MEMBERS, #1442); None for a type that
    contains none, and for a word that names no database object type (an external
    table, a source file)."""
    try:
        return DatabaseObjectListing.object_type(f"{object_type or ''}s").MEMBERS
    except DatabaseError:
        return None
#: A function's parameter groups (#1426), in panel order: each group's heading
#: and the parameter roles it holds (``parameter_role`` of the member's mode).
#: An INOUT parameter (``input_output``) is in both groups (#1451).
_PARAMETER_GROUPS: Final = (("inputs:", "Inputs", frozenset({"input", "input_output"})),
                            ("outputs:", "Outputs", frozenset({"output", "input_output"})))
#: A function's return member (#1481): a column of its returned result, shown
#: among its Outputs -- the output role -- yet never a parameter.
_RETURN: Final = "return"
_OUTPUT_ROLE: Final = "output"

class ObjectMap:
    """One map subject, read, held live, focused and projected.

    It states no presentation (#1215): its governed subject's presentation is
    resolved by Projection.for_subject.
    """

    def __init__(self, subject: dict[str, Any], projection_kind: str,
                 read: dict[str, Any] | DatabaseSchema) -> None:
        """Hold what was read. Use ``for_architecture`` or ``for_schema``.

        A schema map's read is the ``DatabaseSchema`` itself (#1441): its tables,
        views and routines as the database domain's own objects, never their
        serialization. Every other reading's read is its governed reads' rows.
        """
        self.subject = dict(subject)
        self.projection_kind = projection_kind
        #: The mapped objects this map retains (#1488): one per canonical identity --
        #: a database object's whole identity, its signature included; a code
        #: object's published identity -- each holding its own mapping state.
        self._objects: dict[Any, BaseMapObject] = {}
        #: Each name the map draws or a focus names an object by -- a schema table's
        #: name, a drawn node id -- to that object's key: one object, many names.
        self._drawn: dict[str, Any] = {}
        #: The focus lists of _OBJECT_STATE as the Map sequences them: each entry its
        #: object's key and the name it was given by, in the order given.
        self._sequence: dict[str, list[tuple[Any, Any]]] = {}
        #: Each schema's live listing this map has read, its own schema's first.
        self._listings: dict[str, DatabaseSchema] = {}
        #: The live connection a schema map lists another schema through (#1488 C).
        self._connection: Any = None
        self._schema: DatabaseSchema | None = (
            read if projection_kind == SCHEMA_PROJECTION and isinstance(read, DatabaseSchema) else None)
        if projection_kind == SCHEMA_PROJECTION and self._schema is None:
            raise ConfigError("A schema map reads its schema as a DatabaseSchema.")
        if self._schema is not None:
            self._hold_schema(self._schema)
        self._read: dict[str, Any] = read if isinstance(read, dict) else {}
        #: The readings this one object holds (#1304): the active one is
        #: ``projection_kind``; ``focus(reading=...)`` moves between them. An
        #: architecture map read with its flows holds the flow reading too.
        self._readings: tuple[str, ...] = (projection_kind,) + (
            (FLOW_PROJECTION,) if projection_kind == OBJECT_PROJECTION and "flows" in read
            else ())
        #: The selected node (#1099), which a click sets and the projection
        #: highlights. None when nothing is selected.
        self._selected: str | None = None
        self._index_connection: Any = None
        #: The runtime's shared Control: every index read is its governed read (#1360).
        self._control: Any = None
        self._index_installation = ""
        self._database_provider = ""
        self._layout_control: Any = None
        self._layouts: dict[str, dict[str, Any]] = {}
        #: The readings this map has opened (#1490), by kind: each owns its own screen
        #: state and keeps it while inactive; the active one is ``projection_kind``.
        self._kept: dict[str, Any] = {}
        self._open_reading(projection_kind)

    @property
    def _database(self) -> DatabaseSchema:
        """The schema this map reads (#1441); a map of no schema has none to give.

        Raises:
            ConfigError: When this map reads no database schema.
        """
        if self._schema is None:
            raise ConfigError("This map reads no database schema.")
        return self._schema

    # -- the readings this map holds (#1490) ---------------------------------------

    @property
    def _reading(self) -> Any:
        """The active reading: the one ``projection_kind`` names, opened by this map."""
        return self._kept[self.projection_kind]

    def _open_reading(self, kind: str) -> None:
        """Open the reading of ``kind`` on this map, active, at its own opening focus.

        """
        self._kept[kind] = ReadingCommon.of(kind)(self)
        self.projection_kind = kind
        self._focus = dict(self._kept[kind].OPENING)

    # -- the mapped objects this map retains (#1488) -----------------------------

    @property
    def _focus(self) -> dict[str, Any]:
        """The focus as every caller reads it: the active reading's screen, and each
        _OBJECT_STATE list rebuilt from the Map's sequence -- its order and its
        names exactly as given, so commands and saved-layout keys are unchanged."""
        return {key: ([name for _, name in self._sequence.get(key, [])]
                      if key in _OBJECT_STATE else value)
                for key, value in self._reading.screen.items()}

    @_focus.setter
    def _focus(self, focus: dict[str, Any]) -> None:
        """Hold a focus: its _OBJECT_STATE lists as the Map's sequence of the objects
        they name, each object's state set from them; its other keys as the screen.

        Raises:
            ConfigError: When a list names no object this map holds.
        """
        sequence = {key: [(self._named(name), name) for name in focus.get(key) or []]
                    for key in _OBJECT_STATE if key in focus}
        self._reading.screen = {key: (None if key in _OBJECT_STATE else value)
                                for key, value in focus.items()}
        self._sequence = sequence
        for held in self._objects.values():
            for flag in _OBJECT_STATE.values():
                setattr(held.map_state, flag, False)
        for key, entries in sequence.items():
            for named, _ in entries:
                setattr(self._objects[named].map_state, _OBJECT_STATE[key], True)

    def _named(self, name: Any) -> Any:
        """The key of the object a focus list or a drawn node names.

        Raises:
            ConfigError: When the name is no object this map holds.
        """
        if str(name) not in self._drawn:
            raise ConfigError(f"This map holds no object {name!r}.")
        return self._drawn[str(name)]

    def _flagged(self, key: str) -> set[str]:
        """Every name of every object whose state ``key`` names (ruling F: one
        object's state applies wherever it is drawn)."""
        flag = _OBJECT_STATE[key]
        return {name for name, held in self._drawn.items()
                if getattr(self._objects[held].map_state, flag)}

    def _toggle_state(self, key: str, element_id: str, name: str) -> None:
        """Turn one drawn object's ``key`` state off where it is on -- every entry
        naming that object leaves the list -- or on, appended by ``name``."""
        held = self._named(element_id)
        entries = self._sequence.get(key, [])
        kept = [entry for entry in entries if entry[0] != held]
        listed = [one for _, one in (kept if len(kept) != len(entries)
                                     else entries + [(held, name)])]
        focus = {one: value for one, value in self._focus.items() if one != key}
        if listed or key == "opened":
            focus[key] = listed
        self._focus = focus

    def _register(self, requested: Any, canonical: Any) -> BaseMapObject:
        """The one mapped object of ``requested``'s identity: the one held, or the
        canonical object's extension, validated before it is held.

        Raises:
            TypeError: When no mapped extension has the object's exact class.
            AppError: When the object read is not the identity requested --
                schema, name, type and signature, or the published symbol.
        """
        held = self._objects.get(requested)
        if held is not None:
            return held
        mapped = BaseMapObject.of(canonical)
        key = mapped.identity if mapped.IS_CODE_OBJECT else mapped._identity()
        if key != requested:
            raise AppError(f"The object read is {key!r}, not the {requested!r} requested.")
        self._objects[key] = mapped
        return mapped

    def _hold_schema(self, schema: DatabaseSchema) -> None:
        """A live schema listing's tables, views and routines as mapped objects; a
        table of the map's own schema is named by its name and its drawn id."""
        self._listings[schema.schema] = schema
        for extension in _LIVE_EXTENSIONS:
            for entry in getattr(schema, extension.SUBJECT.KIND):
                requested = (schema.schema, entry.identity.name, extension.INDEX_OBJECT_TYPE,
                             str(getattr(entry.identity, "signature", "") or ""))
                self._register(requested, entry)
                if extension is MapTable and schema is self._schema:
                    self._drawn[entry.identity.name] = requested
                    self._drawn[f"{_TABLE}{entry.identity.name}"] = requested

    def _listing(self, schema: str) -> DatabaseSchema:
        """The live listing of ``schema``: the map's own, or read once through the
        live connection (#1488 C) -- a failed read stays a failure.

        Raises:
            AppError: When this map holds no live connection to list another schema.
        """
        if schema not in self._listings:
            if self._connection is None:
                raise AppError(f"This map has no live connection to list schema {schema!r}.")
            self._hold_schema(DatabaseSchema.read(self._connection.handle(), self._connection.name,
                                                  self.subject["catalog"], schema))
        return self._listings[schema]

    def _hold_node(self, node: dict[str, Any], *also: str) -> None:
        """The mapped object a drawn node names, held and named by the node's id
        (and ``also``): a Python object through IndexObject.read; a database object
        from its schema's live listing where its type is a live one and the listing
        holds it, else as its indexed reference. A node naming neither (a source
        file) names no subject.

        Raises:
            AppError: When a symbol is not published, or a listing holds more than one
                object of the identity.
        """
        identity = node.get("identity") or {}
        if _python_object(node):
            symbol = int(str(node["id"]).split(":", 1)[1])
            requested: Any = IndexIdentity(CODE_SYMBOL, symbol)
            if requested not in self._objects:
                read = IndexObject.read(self._control, symbol)
                if read is None:
                    raise AppError(f"The index publishes no symbol {symbol}.")
                self._register(requested, read)
        elif identity.get("object_type"):
            requested = (str(identity["schema"]), str(identity["name"]),
                         str(identity["object_type"]), str(identity.get("signature") or ""))
            if requested not in self._objects:
                self._register(requested, self._database_object(*requested))
        else:
            return
        for name in (str(node["id"]), *also):
            self._drawn[name] = requested

    def _database_object(self, schema: str, name: str, object_type: str,
                         signature: str) -> Any:
        """The canonical object of one indexed database identity: its live object
        where its type is a live one and its schema's live listing holds it, else
        the indexed reference -- absence is the listing's answer, never an error.

        Raises:
            AppError: When the listing holds more than one object of the identity.
        """
        live = next((one for one in _LIVE_EXTENSIONS if one.INDEX_OBJECT_TYPE == object_type),
                    None)
        if live is not None:
            matches = [entry for entry in getattr(self._listing(schema), live.SUBJECT.KIND)
                       if entry.identity.name == name
                       and str(getattr(entry.identity, "signature", "") or "") == signature]
            if len(matches) > 1:
                raise AppError(f"The live schema {schema!r} holds {len(matches)} "
                               f"{object_type} {name!r}.")
            if matches:
                return matches[0]
        return IndexedDatabaseObject(schema=schema, name=name, object_type=object_type,
                                     signature=signature)

    def bind_layout(self, control: Any) -> None:
        """Use the existing Control for this map's geometry, without replacing the map."""
        self._layout_control = control

    def _layout_scope(self) -> dict[str, Any]:
        return {"reading": self.projection_kind,
                "focus": {key: value for key, value in self._focus.items() if key != "shown_neighbours"}}

    def _layout(self, scope: dict[str, Any]) -> dict[str, Any]:
        if self._layout_control is None:
            raise ConfigError("This map has no layout persistence connection.")
        key = json.dumps(scope, sort_keys=True)
        if key not in self._layouts:
            if scope != self._layout_scope():
                raise ConfigError("This map has not opened the requested layout scope.")
            row = self._layout_control.map_layout(scope["reading"], self.subject, scope["focus"])
            geometry = row["geometry"] if row else None
            self._layouts[key] = {"geometry": geometry, "saved": geometry,
                                  "revision": int(row["revision"]) if row else 0}
        return self._layouts[key]

    def edit_layout(self, geometry: dict[str, Any], scope: dict[str, Any]) -> None:
        """Hold a reported geometry edit; only Save writes it."""
        if self._layout_control is None:
            raise ConfigError("This map has no layout persistence connection.")
        if not isinstance(geometry, dict) or not {"elements", "positions", "pan", "zoom"} <= geometry.keys():
            raise ConfigError("A map layout edit requires its graph geometry.")
        # ``routes``: the reader's routing of the lines they moved (#1426), by line id --
        # held by layouts saved before #1456, read and ignored. ``widths``: the width
        # the reader dragged a panel to (#1459), by panel id.
        if geometry.keys() - {"elements", "positions", "pan", "zoom", "viewport", "routes", "widths"}:
            raise ConfigError("A map layout contains geometry only.")
        try:
            copied = json.loads(json.dumps(geometry, allow_nan=False))
        except (TypeError, ValueError) as exc:
            raise ConfigError("A map layout must contain finite JSON geometry.") from exc
        self._layout(scope)["geometry"] = copied

    def save(self, scope: dict[str, Any]) -> None:
        """Save the held geometry and re-read its authoritative revision."""
        held = self._layout(scope)
        if held["geometry"] is None:
            raise ConfigError("This map has no geometry to save.")
        self._layout_control.save_map_layout(scope["reading"], self.subject, scope["focus"],
                                             held["geometry"], held["revision"])
        row = self._layout_control.map_layout(scope["reading"], self.subject, scope["focus"])
        if row is None:
            raise ConfigError("The saved map layout could not be recovered.")
        held.update(geometry=row["geometry"], saved=row["geometry"], revision=int(row["revision"]))

    def load(self, scope: dict[str, Any]) -> None:
        """Hold the saved arrangement again for this scope (#1426); nothing is written."""
        held = self._layout(scope)
        if held["saved"] is None:
            raise ConfigError("This map has no saved layout to open.")
        held["geometry"] = json.loads(json.dumps(held["saved"]))

    def layout_projection(self) -> dict[str, Any]:
        """Geometry and the exact commands this live map permits."""
        scope = self._layout_scope()
        held = self._layout(scope)
        actions = [{"role": {"act": "set", "on": "map_layout"},
                    "command": {"command": "map", "action": "edit_layout", "scope": scope},
                    "inputs": {"geometry": ["geometry"]}}]
        if held["geometry"] is not None and held["geometry"] != held["saved"]:
            actions.append({"role": {"act": "save", "on": "map_layout"},
                            "command": {"command": "map", "action": "save", "scope": scope}})
        # Open from save (#1426): only where this scope has a saved arrangement.
        if held["saved"] is not None:
            actions.append({"role": {"act": "load", "on": "map_layout"},
                            "command": {"command": "map", "action": "load", "scope": scope}})
        return {"key": json.dumps(scope, sort_keys=True), "revision": held["revision"],
                "geometry": json.loads(json.dumps(held["geometry"])), "actions": actions}

    # -- opening ---------------------------------------------------------------

    @classmethod
    def for_architecture(cls, connection: Any, installation: str, control: Any) -> "ObjectMap":
        """The estate's object map: its five reads through the shared Control (#1360).

        Args:
            connection: The shared Connection the host resolved, held for the
                map's later index reads; never opened or closed here.
            installation: The installation the map subject names.
            control: The runtime's shared Control, whose governed reads
                (``code.f_object_map_*``) answer the five object-map reads.
        """
        readers = {
            "claims": control.object_map_claims,
            "relationships": control.object_map_relationships,
            "placements": control.object_map_placements,
            "areas": control.object_map_areas,
            "area_links": control.object_map_area_links,
        }
        read = {name: [dict(row) for row in readers[name]()] for name in _OBJECT_READS}
        held = cls({"kind": "inferred_architecture", "installation": installation},
                   OBJECT_PROJECTION, read)
        held._index_connection = connection
        held._control = control
        return held

    @classmethod
    def for_application(cls, connection: Any, application: str, control: Any) -> "ObjectMap":
        """The selected application's input flows, with no estate-level navigation.

        The four flow reads are the shared Control's governed reads (#1360).
        """
        readers = {
            "flows": control.object_map_flows,
            "flow_commands": control.object_map_flow_commands,
            "flow_operations": control.object_map_flow_operations,
            "flow_requests": control.object_map_flow_requests,
        }
        read = {name: [dict(row) for row in readers[name]()] for name in _FLOW_READS}
        read["flows"] = [row for row in read["flows"] if row["entry_repository_key"] == application]
        for name in ("flow_commands", "flow_operations", "flow_requests"):
            read[name] = [row for row in read[name] if row["application_name"] == application]
        held = cls({"kind": "application", "application": application}, FLOW_PROJECTION, read)
        held._index_connection = connection
        held._control = control
        held.focus(application=application)
        return held

    @classmethod
    def for_schema(cls, connection: Any, catalog: str, schema: str, *,
                   index_connection: Any = None, installation: str = "",
                   control: Any = None) -> "ObjectMap":
        """One database schema's map, from the canonical database read.

        The schema and its tables are read as the database domain's own objects
        (``DatabaseSchema.read``); the map keeps their serialization to draw.

        Args:
            connection: The shared Connection the subject names, resolved by the
                host; never opened or closed here.
            catalog: The schema's catalog, as the subject names it.
            schema: The schema.
        """
        read = DatabaseSchema.read(connection.handle(), connection.name, catalog, schema)
        held = cls({"kind": "database_schema", "connection": connection.name,
                    "catalog": catalog, "schema": schema}, SCHEMA_PROJECTION, read)
        held._index_connection = index_connection
        held._index_installation = installation
        held._database_provider = str(getattr(connection, "provider", "") or "")
        held._control = control
        held._connection = connection
        return held

    # -- behaviour ---------------------------------------------------------------

    def focus(self, **focus: Any) -> None:
        """Move the focus to the screen named, as the path names it.

        ``reading`` names which of this object's readings the screen is of
        (#1304): given alone it switches the active reading, which comes back
        as it was left; given with a screen it switches and then focuses.

        Raises:
            ConfigError: When the screen names nothing this map holds.
        """
        if "reading" in focus:
            reading = str(focus.pop("reading") or "")
            if reading not in self._readings:
                raise ConfigError(f"This map holds no reading {reading!r}.")
            if reading != self.projection_kind:
                self._switch_reading(reading)
            if not focus:
                return
        self._reading.focus(focus)

    def _switch_reading(self, reading: str) -> None:
        """Make ``reading`` the active one (#1490): the reading left keeps its own focus
        and path; the named reading comes back as it was left, or opens. The selection
        is the screen's and does not travel."""
        if reading in self._kept:
            self.projection_kind = reading
        else:
            self._open_reading(reading)
        self._selected = None
        self._reading.edge_inspection = None

    def click(self, node_id: str | None) -> None:
        """Select (#1099): the node becomes the selection; the projection
        highlights its connections. A click on no node clears it. Never opens.

        Whether a node is one this map holds is its own inventory's answer,
        checked before anything changes.

        Raises:
            ConfigError: When the node is none this map holds.
        """
        if not node_id:
            self._selected = None
            self._reading.edge_inspection = None
            return
        node_id = str(node_id)
        if node_id.startswith(_TOGGLE) and node_id in self._reading.lineage_ids:
            # The header's +/- (#1426) shows or hides its object's columns; the
            # selection stays as it was.
            self._toggle_open(node_id[len(_TOGGLE):])
            return
        if node_id.startswith(_NEIGHBOURS) and node_id in self._reading.lineage_ids:
            self._toggle_connections(node_id[len(_NEIGHBOURS):], "shown_neighbours")
            return
        for prefix, key in _HIDDEN_LINES:
            if node_id.startswith(prefix) and node_id in self._reading.lineage_ids:
                # The header's connections control hides or restores the object's
                # column lines; its relationships control its header lines.
                self._toggle_connections(node_id[len(prefix):], key)
                return
        # A header names its object: a click on it selects that object; a line
        # through a relationship pill (#1477) is its pill's.
        node_id = self._reading.pill_lines.get(node_id, self._header_object(node_id))
        if node_id not in self._reading.lineage_ids and not self._reading.holds(node_id) \
                and not any(e["id"] == node_id for e, _ in self._reading.scope()[1]):
            raise ConfigError(f"The map has no node {node_id!r}.")
        self._selected = node_id
        self._reading.edge_inspection = None

    def context_click(self, node_id: str) -> dict[str, Any] | None:
        """Open (#1099, #1218): a right-click on a claim opens the subject it represents.

        Validity is this map's own inventory's answer, never the screen on show,
        so the same claim opens from any focus. A node this map holds that is no
        claim has no opening behavior; an area leaves the focus unchanged.
        Database-map nodes return their existing database or source-file opening.
        A claim shows its owner's File, and the map says only which File that is:
        its canonical identity, a configured file beneath the apps root.

        Returns:
            The selected subject's standard identity envelope, naming no
            application or panel. None for an architecture area.

        Raises:
            ConfigError: When the node is none this map holds, or the claim names
                no owner file.
        """
        return self._reading.open(self._header_object(str(node_id or "")))

    def _python_member(self, node_id: str) -> dict[str, Any] | None:
        """A drawn Python member row's identity (#1464, #1489): the row the context read
        chose to draw, resolved to its class's retained object and that object's
        canonical owned member -- its kind, qualified name and dotted identity, and its
        class's file with the member's own line. None when the node is no drawn member row.

        Raises:
            AppError: When the drawn row's class is no published class owning it.
        """
        if node_id not in self._reading.lineage_ids or self._reading.table_context is None:
            return None
        holder = next((node for node in self._reading.table_context["nodes"] if _python_object(node)
                       and any(one["id"] == node_id for one in node.get("members") or [])), None)
        if holder is None:
            return None
        owner = self._objects[self._named(holder["id"])]
        symbol = int(node_id.split(":", 1)[1])
        member = next((one for one in getattr(owner, "members", ())
                       if one.code_symbol_id == symbol), None)
        if not isinstance(owner, IndexClass) or member is None:
            raise AppError(f"The index publishes no class owning member {node_id!r}.")
        return {"object_type": member.symbol_kind, "name": member.qualified_name,
                "dotted_identity": owner.member_dotted_identity(member),
                "repository_key": owner.location.repository_key,
                "relative_path": owner.location.relative_path,
                "start_line": member.start_line}

    @staticmethod
    def _python_opening(identity: dict[str, Any]) -> dict[str, Any]:
        """A Python object's or member's opening (#1464): its file, at its definition
        line where the read states one."""
        line = int(identity.get("start_line") or 0)
        return {"identity": {"kind": _CLAIM_FILE_KIND, "root": _CLAIM_FILE_ROOT,
                             "relative_path": f"{identity['repository_key']}/{identity['relative_path']}"},
                **({"focus": {"line": line}} if line > 0 else {})}

    def double_click(self, node_id: str) -> None:
        """Drill into the node's map context: the active reading's double-click."""
        self._reading.double_click(self._header_object(str(node_id or "")))

    def _mapped_edge(self, edge_id: str) -> _Mapped | None:
        """A visible code-map relationship and its existing index row."""
        if self.projection_kind != OBJECT_PROJECTION:
            return None
        return next((pair for pair in self._reading.scope()[1] if pair[0]["id"] == edge_id), None)

    def _read_edge_evidence(self, row: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Read supporting call sites through the existing canonical-region view."""
        if row is None or self._control is None:
            raise AppError("This map has no configured index connection for relationship evidence.")
        if "canonical_object_id" in row:
            sources = [row["canonical_object_id"]]
            targets = [row["linked_canonical_object_id"]]
        else:
            sources = sorted({p["canonical_object_id"] for p in self._read.get("placements", [])
                              if p["inferred_architecture_area_id"] == row["from_area_id"]})
            targets = sorted({p["canonical_object_id"] for p in self._read.get("placements", [])
                              if p["inferred_architecture_area_id"] == row["to_area_id"]})
        if not sources or not targets:
            return []
        return [dict(r) for r in self._control.object_map_edge_evidence(sources, targets)]

    def projection(self) -> dict[str, Any]:
        """The focused screen: nodes, edges, the path back, the details, and the
        selected node with the connections it highlights -- beside its subject
        identity (``subject``) and which screen it is (``projection``)."""
        screen = self._reading.project()
        # A column-lineage selection (#1426) is marked by the schema projection
        # itself: upstream, downstream, and everything else subdued.
        selected = (screen.pop("selected") if screen.pop("marked", False)
                    else self._marked(screen["nodes"], screen["edges"]))
        return {
            "subject": dict(self.subject),
            "projection": self.projection_kind,
            **({"layout": self.layout_projection()} if self._layout_control is not None else {}),
            # Every reading this one object holds (#1304); the active one is ``projection``.
            "readings": list(self._readings),
            "reading_labels": {one: _READING_LABELS.get(one, one) for one in self._readings},
            "focus": dict(self._focus),
            "selected": selected,
            "notice": self._reading.notice(screen),
            **screen,
        }

    def inspect(self) -> dict[str, Any]:
        """What this map is, where it is focused, and the map structure there (#1199 S4).

        The map's own semantic state, independent of how it is drawn: its subject,
        which map it is, its focus and the path to it, its selection (under the
        map's own rule: a selection belongs to its screen), and the elements and
        relations of the FOCUSED scope as map identities -- id, kind, label, the
        identity they map and their role relative to the focus. It identifies and
        relates the mapped things; it does not redefine, evaluate, measure or
        describe them (no claim details or outcome, counts, weights, direct flags,
        columns), and it carries no presentation (panel type, legend, highlight).
        Read only: nothing moves.
        """
        elements, relations = self._reading.scope()
        held = [dict(element) for element, _ in elements]
        # A Python class's drawn member row (#1464) is a selection too: an explain names
        # it, and the explaining AI reads exactly which member through this read.
        member = self._reading.selected_member()
        return {
            "subject": dict(self.subject),
            "map": self.projection_kind,
            "focus": dict(self._focus),
            "path": [{"value": step["value"], "label": step["label"]}
                     for step in self._reading.path()],
            "selected": self._selection_in({element["id"] for element in held}
                                           | {edge["id"] for edge, _ in relations}
                                           | ({str(self._selected)} if member else set())),
            **({"selected_member": member} if member else {}),
            "elements": held,
            "relations": [dict(relation) for relation, _ in relations],
        }

    def explain_member(self, node_id: str) -> dict[str, Any] | None:
        """The member an explain gesture names (#1399, #1426); None when the node is none.

        A drawn column row, transform or line is a member of this running map
        (#1429): it becomes the map's selection -- the state its lineage read
        answers -- and its identity is what the BFF explains from this map
        (``member`` beside what the map holds of it). An object -- a panel or its
        header -- is not a member: it goes on to be opened by its owner, as before.
        """
        node_id = str(node_id or "")
        # A row standing for another -- an INOUT parameter's Outputs row (#1451) --
        # explains what it stands for, as every other gesture acts on it.
        return self._reading.explain(self._header_object(node_id)) if node_id else None

    def column_lineage(self, limit: int | None = None) -> dict[str, Any]:
        """The selected member's full lineage (#1426, #1429), for the AI: the map's
        governed read.

        ``object_map.column_lineage``: the focused-lineage read a double-click draws
        (code.f_object_map_column_focus), with NO depth -- the full reach
        code.f_db_reachable answers; the map's three steps are how it is drawn, not
        how far impact goes. For a selected column or transform: every column it
        derives from or feeds, every transform between with where it sits, its role
        and full expression, and each derivation step with its evidence. For a
        selected line: its relationship, ends, key columns and evidence as the map
        holds them, and the lineage of each end that is a column. ``limit`` (the
        calling tool's governed limit) bounds the items answered, nearest first;
        the totals, the deepest step and whether it was truncated are always said.
        Read only.

        Raises:
            AppError: When no column, transform or line of this map is selected, or
                the read refuses.
        """
        selected = str(self._selected or "")
        if selected.startswith("db:") and (selected in self._reading.member_identities
                                           or selected in self._reading.lineage_ids):
            return self._member_lineage(selected, limit)
        screen = self.projection() if selected else {"nodes": [], "edges": []}
        line = next((edge for edge in screen["edges"] if edge["id"] == selected), None)
        if line is None:
            raise AppError("The map has no selected column, transform or line to read the "
                           "lineage of.")
        names = {node["id"]: node.get("label") or node["id"] for node in screen["nodes"]}
        ends = [one for one in (line.get("from", line["source"]), line.get("to", line["target"]))
                if one in self._reading.member_identities]
        return {"line": {
                    "id": line["id"], "relationship": line["kind"],
                    "reference_kind": line.get("reference_kind"),
                    "source": names.get(line["source"], line["source"]),
                    "target": names.get(line["target"], line["target"]),
                    "constraint": line.get("constraint"),
                    "columns": line.get("columns"),
                    "referenced_columns": line.get("referenced_columns"),
                    "through": line.get("via"),
                    "evidence": line.get("evidence") or []},
                "ends": [self._member_lineage(one, limit) for one in ends]}

    def _member_lineage(self, member: str, limit: int | None) -> dict[str, Any]:
        """One column's or transform's full lineage, bounded by ``limit`` (#1429)."""
        read = self._read_column_focus(member, None, _LINEAGE_MEMBERS)
        reach = ("depth", "upstream", "downstream")
        nodes = sorted(read["nodes"], key=lambda one: (one["depth"], one["schema"],
                                                        one["object"], one["ordinal"] or 0))
        columns = [{"id": one["id"], "schema": one["schema"], "object": one["object"],
                    "object_type": one["object_type"], "column": one["name"],
                    "data_type": one["data_type"], **{key: one[key] for key in reach}}
                   for one in nodes if one["member_kind"] == "column"]
        transforms = [{"id": one["id"],
                       "label": _transform_label(one["role"], one["expression"], one["name"]),
                       "role": one["role"], "expression": one["expression"],
                       "schema": one["schema"], "object": one["object"],
                       "object_type": one["object_type"], **{key: one[key] for key in reach}}
                      for one in nodes if one["member_kind"] != "column"]
        steps = [{"source": edge["source"], "target": edge["target"],
                  "kind": edge["kind"], "evidence": edge.get("evidence") or []}
                 for edge in read.get("edges") or []]
        start = next(one for one in read["nodes"] if one["id"] == member)

        def bounded(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return items if limit is None else items[:limit]

        # A column keeps the identity it is answered by (#1426); any other member
        # says what it is.
        named = ({"column": {"id": member, **self._reading.member_identities[member]}}
                 if member in self._reading.member_identities else
                 {"member": {"id": member, "member_kind": start["member_kind"],
                             "schema": start["schema"], "object": start["object"],
                             "object_type": start["object_type"], "name": start["name"]}})
        return {**named, "depth": _COLUMN_FOCUS_DEPTH,
                "max_depth": max((one["depth"] for one in nodes), default=0),
                "totals": {"columns": len(columns), "transforms": len(transforms),
                           "steps": len(steps)},
                "limit": limit,
                "truncated": limit is not None and any(
                    len(items) > limit for items in (columns, transforms, steps)),
                "columns": bounded(columns), "transforms": bounded(transforms),
                "steps": bounded(steps)}

    def _selection_in(self, ids: set[str]) -> str | None:
        """The selection, where it is one of ``ids`` -- the scope it belongs to -- else None."""
        return self._selected if self._selected in ids else None

    def _marked(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> str | None:
        """Mark the selected node and its connections on this screen; the selection shown.

        ``highlight`` on every node and edge: ``focus`` the selected node,
        ``first`` it and what it links to directly (and the links among those),
        ``second`` what those link to next -- empty when nothing on this screen
        is selected.
        """
        selected = self._selection_in({node["id"] for node in nodes} | {edge["id"] for edge in edges})
        chosen_edge = next((edge for edge in edges if edge["id"] == selected), None)
        if chosen_edge is not None:
            endpoints = {chosen_edge["source"], chosen_edge["target"]}
            for node in nodes:
                node["highlight"] = ["first"] if node["id"] in endpoints else []
            for edge in edges:
                edge["highlight"] = ["focus", "first"] if edge["id"] == selected else []
            return selected
        # An object panel's genealogy is between objects (#1426): a line ending at
        # one of a panel's rows ends at that panel, however far it is expanded --
        # but at a selected row (a Python member, #1464), which is the selection's own.
        panels = {node["id"] for node in nodes if node.get("expandable")}
        owner = {node["id"]: node["parent"] for node in nodes
                 if node.get("parent") in panels and node["id"] != selected}

        def ends_of(edge: dict[str, Any]) -> set[str]:
            return {owner.get(edge["source"], edge["source"]),
                    owner.get(edge["target"], edge["target"])}

        near: dict[str, set[str]] = {}
        for edge in edges:
            source, target = (owner.get(edge["source"], edge["source"]),
                              owner.get(edge["target"], edge["target"]))
            near.setdefault(source, set()).add(target)
            near.setdefault(target, set()).add(source)
        # A transform is between the objects it joins, never a generation of its
        # own: the objects beyond it are as near as it is, and it is marked with them.
        between = {node["id"] for node in nodes if node.get("kind") == "transform"}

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
        for node in nodes:
            node["highlight"] = (["focus", "first"] if node["id"] == selected else
                                 ["first"] if node["id"] in first else
                                 ["second"] if node["id"] in second else [])
        for edge in edges:
            ends = ends_of(edge)
            edge["highlight"] = (["first"] if selected in ends or ends <= first else
                                 ["second"] if ends & first and ends & second else [])
        return selected

    def _legend(self) -> list[dict[str, str]]:
        """The shape/color key carried with this map's projection, per reading."""
        if self.projection_kind == FLOW_PROJECTION:
            if self._focus.get("flow") and not self._focus.get("detail"):
                return [
                    {"label": "Start / return", "shape": "ellipse", "color": "var(--good)"},
                    {"label": "Activity / subprocess", "shape": "round-rectangle", "color": "#7a8794"},
                    {"label": "Decision / loop", "shape": "diamond", "color": "#c79a2b"},
                    {"label": "Static primary route", "shape": "line", "color": "var(--accent)"},
                    {"label": "Alternative route", "shape": "line", "color": "var(--muted)"},
                    {"label": "Failure / refusal", "shape": "line", "color": "var(--bad)"},
                ]
            return [
                {"label": "Application / entry point", "shape": "ellipse", "color": "#4a6fa5"},
                {"label": "Entry symbol", "shape": "round-rectangle", "color": "#3f9b5f"},
                {"label": "Statement / call" if self._focus.get("detail") else "Operation / object interaction",
                 "shape": "round-rectangle", "color": "#7a8794"},
                {"label": "Indexing boundary", "shape": "round-rectangle", "color": "#c79a2b"},
                {"label": "Control transition" if self._focus.get("detail") else "Indexed normal path",
                 "shape": "line", "color": "var(--muted)"},
                {"label": "Partial indexed path", "shape": "line", "color": "#c79a2b"},
                {"label": "Selected / adjacent steps", "shape": "line",
                 "color": "var(--selected-edge, var(--accent))"},
            ]
        return [
            {"label": "Architecture area", "shape": "ellipse", "color": "#4a6fa5"},
            {"label": "Object — unevaluated", "shape": "round-rectangle", "color": "#7a8794"},
            {"label": "Object — supported", "shape": "round-rectangle", "color": "#3f9b5f"},
            {"label": "Object — unprovable", "shape": "round-rectangle", "color": "#c79a2b"},
            {"label": "Object — contradicted", "shape": "round-rectangle", "color": "#c0453b"},
            {"label": "Selected / first-order links", "shape": "line", "color": "var(--selected-edge, var(--accent))"},
            {"label": "Second-order links", "shape": "line", "color": "var(--progress-fill, var(--accent))"},
        ]

    # -- relationship pills (#1477) --------------------------------------------

    def _relationship_pills(self, nodes: list[dict[str, Any]],
                            edges: list[dict[str, Any]]) -> None:
        """Draw each relationship line of a procedure or function through a pill
        (#1477): the existing transform node, inline between its two objects,
        labelled with what the relationship does.

        A line whose published operations change data -- creating the table, a
        write -- is a transform and keeps the transform's icon; any other (a call,
        a read, a reference) is a relationship, its pill without it. The line is
        replaced by its two halves through the pill -- one node, two lines, never
        a second connection for the same operation. Only object-to-object lines
        between drawn database or code objects: column lines are untouched.
        """
        from rey_lib.db.postgres_references import CREATE_OPERATIONS, WRITE_OPERATIONS

        self._reading.pills = {}
        self._reading.pill_lines = {}
        drawn = {node["id"]: node for node in nodes if not node.get("parent")
                 and node.get("kind") != "transform"}
        # A line may end at a panel's row -- a Python member's (#1461): its object
        # is the panel holding it.
        holder = {node["id"]: node["parent"] for node in nodes if node.get("parent") in drawn}
        changing = set(WRITE_OPERATIONS) | set(CREATE_OPERATIONS)
        kept: list[dict[str, Any]] = []
        for edge in edges:
            statements = edge.pop("statements", None) or []
            ends = (drawn.get(holder.get(edge["source"], edge["source"])),
                    drawn.get(holder.get(edge["target"], edge["target"])))
            # Column lines (a derivation, a key between columns) are never a relationship's.
            if (edge.get("kind") in _COLUMN_LINE_KINDS or None in ends
                    or not any(self._routine_end(one["id"]) for one in ends)):
                kept.append(edge)
                continue
            operations = [str(one) for one in edge.get("operations") or []]
            pill = f"{_PILL}{edge['id']}"
            relationship = not changing & set(operations)
            created = str(ends[1].get("kind") or "")
            nodes.append({"id": pill, "kind": "transform", "relationship": edge["id"],
                          "label": " · ".join(_operation_label(one, created) for one in operations)
                          or _operation_label(_PILL_KIND_LABELS.get(edge["kind"], edge["kind"])),
                          **({"role": _RELATIONSHIP_PILL} if relationship else {})})
            halves = [{**edge, "id": f"{edge['id']}{_FROM_PILL}", "target": pill},
                      {**edge, "id": f"{edge['id']}{_TO_PILL}", "source": pill}]
            for half in halves:
                half.pop("operations", None)
                self._reading.pill_lines[half["id"]] = pill
            kept.extend(halves)
            self._reading.pills[pill] = {"edge": edge, "statements": statements}
            self._reading.lineage_ids |= {pill, *(half["id"] for half in halves)}
        edges[:] = kept

    def _routine_end(self, node_id: str) -> bool:
        """Whether a relationship's drawn end is a routine (#1489): the end resolved to
        its retained mapped object, which states it; an end naming no object (an
        external table) is none."""
        held = self._drawn.get(node_id)
        return held is not None and self._objects[held].is_routine

    def _pill_details(self, nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
        """A selected pill's relationship and the statements responsible for it (#1477),
        as the index states them; None when no pill is selected."""
        held = self._reading.pills.get(self._selected or "")
        if held is None:
            return None
        edge = held["edge"]
        names = {node["id"]: node.get("label", node["id"]) for node in nodes}
        label = next((node["label"] for node in nodes if node["id"] == self._selected), "")
        rows = [["Relationship", label],
                ["Source", names.get(edge["source"], edge["source"])],
                ["Target", names.get(edge["target"], edge["target"])]]
        created = next((str(node.get("kind") or "") for node in nodes
                        if node["id"] == edge["target"]), "")
        for one in held["statements"]:
            rows.append([f"Statement {one['path']} · line {one.get('line') or '?'}",
                         f"{_operation_label(one.get('operation') or one['statement'], created)}: "
                         f"{one.get('text') or ''}"])
        if not held["statements"]:
            rows.append(["Statements", "none published for this relationship"])
        return {"rows": rows}

    # -- column lineage on the schema projection (#1426) ----------------------

    def _view_actions(self, openable: list[dict[str, Any]],
                      panels: list[dict[str, Any]]) -> dict[str, Any]:
        """The whole view's controls (#1426), as declared actions (#1151): each its role
        and the complete command that takes it.

        The visibility toggles (Map Options): each generation -- on a map focused on
        one object -- and each object type, shown (``hide`` it) or hidden (``show``
        it). Then, of the objects shown, only the +/- that applies now -- expand (one
        closed) or collapse (all open); a hidden object keeps whether it is open.
        Then hide every shown object's connections (none hidden) or show them all.
        ``openable`` and ``panels`` are the objects shown."""
        actions: list[dict[str, Any]] = []
        focused = (not self._focus.get("column") and self._reading.table_context is not None
                   and any(self._focus.get(key) for key in ("table", "node", "object")))
        for on, key, value in (_GENERATION_TOGGLES if focused else ()) + _TYPE_TOGGLES:
            hidden_values = list(self._focus.get(key) or [])
            hidden = value in hidden_values
            values = [one for one in hidden_values if one != value] if hidden else hidden_values + [value]
            focus = {name: held for name, held in self._focus.items() if name != key}
            actions.append({"role": {"act": _SHOW if hidden else _HIDE, "on": on},
                            "command": {"command": "focus", "focus": {
                                **focus, **({key: sorted(values)} if values else {})}}})
        if openable:
            every = [str(element.get("table") or element["id"]) for element in openable]
            opened = self._flagged("opened")
            closed = any(element["id"] not in opened and element.get("table") not in opened
                         for element in openable)
            # A hidden object stays as open or closed as it was.
            kept = [one for one in self._focus.get("opened") or []
                    if one not in every and not any(one == element["id"] for element in openable)]
            actions.append({"role": {"act": _EXPAND if closed else _COLLAPSE, "on": "opened"},
                            "command": {"command": "focus", "focus": {
                                **self._focus, "opened": (every if closed else []) + kept}}})
        objects = [element["id"] for element in openable + panels]
        # Column lines and header lines each hide on their own (#1426).
        for _, on in _HIDDEN_LINES if objects else ():
            hidden = bool(self._focus.get(on))
            focus = {key: value for key, value in self._focus.items() if key != on}
            actions.append({"role": {"act": _SHOW if hidden else _HIDE, "on": on},
                            "command": {"command": "focus", "focus": {
                                **focus, **({} if hidden else {on: objects})}}})
        return {"actions": actions} if actions else {}

    def _lineage_toggle(self) -> dict[str, Any]:
        """The toolbar's Transforms toggle: whether it is on, and the focus a press sends."""
        detail = self._focus.get("lineage") == _DERIVATION_DETAIL
        return {"id": "lineage", "label": _DERIVATION_DETAIL_LABEL, "pressed": detail,
                "focus": {**self._focus,
                          "lineage": _COLUMN_FLOW if detail else _DERIVATION_DETAIL}}

    def _er_headers(self, nodes: list[dict[str, Any]], openable: list[dict[str, Any]],
                    expanded: set[str], panels: list[dict[str, Any]]) -> None:
        """Every table, view and function one panel (#1426): a header row with its
        type and fully qualified name, and on it (``beside`` the header, right to
        left in ``ordinal`` order) a table's or view's +/- that shows or hides its
        columns, and every panel's controls that hide or restore its column lines
        and its header lines, each on its own."""
        boxes = {element["id"] for element in openable}
        code = {element["id"] for element in panels}
        hidden = self._flagged("hidden_connections")
        unrelated = self._flagged("hidden_relationships")
        neighbours = self._flagged("shown_neighbours")
        for node in list(nodes):
            if node["id"] not in boxes | code:
                continue
            if _python_object(node):
                # A Python class or function (#1461): its dotted identity and its kind.
                title = str(node.get("label") or "")
                object_type = str((node.get("identity") or {}).get("object_type") or "")
            else:
                schema, name, object_type = self._opened_identity(node)
                title = f"{schema}.{name}"
                # A table or view panel heads as its panel (#1476): a temporary table
                # as a table; its identity keeps its own type.
                object_type = node["kind"] if node.get("kind") in _OPENABLE else object_type
            node["expandable"] = True
            node["expanded"] = node["id"] in expanded
            header = f"{_HEADER}{node['id']}"
            nodes.append({"id": header, "kind": "header", "parent": node["id"],
                          "label": title, "object_type": object_type,
                          "ordinal": 0})
            self._reading.lineage_ids.add(header)
            if node["id"] in boxes:
                nodes.append({"id": f"{_TOGGLE}{node['id']}", "kind": "toggle",
                              "parent": node["id"], "beside": header, "label": "",
                              "expanded": node["id"] in expanded, "pressed": node["id"] in expanded,
                              "action_id": "toggle_object_columns",
                              "ordinal": 0})
                self._reading.lineage_ids.add(f"{_TOGGLE}{node['id']}")
            nodes.append({"id": f"{_LINKS}{node['id']}", "kind": "links",
                          "parent": node["id"], "beside": header, "label": "",
                          "hidden": node["id"] in hidden, "pressed": node["id"] not in hidden,
                          "action_id": "hide_connections",
                          "ordinal": 1})
            self._reading.lineage_ids.add(f"{_LINKS}{node['id']}")
            nodes.append({"id": f"{_RELATIONS}{node['id']}", "kind": "relations",
                          "parent": node["id"], "beside": header, "label": "",
                          "hidden": node["id"] in unrelated, "pressed": node["id"] not in unrelated,
                          "action_id": "hide_relationships",
                          "ordinal": 2})
            self._reading.lineage_ids.add(f"{_RELATIONS}{node['id']}")
            nodes.append({"id": f"{_NEIGHBOURS}{node['id']}", "kind": "neighbours",
                          "parent": node["id"], "beside": header, "label": "", "ordinal": 3,
                          "pressed": node["id"] in neighbours, "action_id": "toggle_immediate_relations"})
            self._reading.lineage_ids.add(f"{_NEIGHBOURS}{node['id']}")
            # The pill the header's controls sit in, one outline around them all.
            nodes.append({"id": f"{_CONTROLS}{node['id']}", "kind": "controls",
                          "parent": node["id"], "wraps": header, "label": ""})

    @staticmethod
    def _is_code_object(element: dict[str, Any]) -> bool:
        """A database object on the screen that is no table or view (a function, a
        procedure): it has an indexed object type, and is no source file."""
        identity = element.get("identity") or {}
        return (element.get("kind") not in _OPENABLE and element.get("role") != "file"
                and bool(identity.get("object_type")))

    @classmethod
    def _opens(cls, element: dict[str, Any]) -> bool:
        """Whether a drawn object opens to show its rows (#1426): its type contains
        members (#1442) -- a table's or view's columns, a routine's parameters, a
        Python class's members as the read lists them (#1461)."""
        if _python_object(element):
            return bool(element.get("members"))
        if element.get("kind") in _OPENABLE:
            return _members_of(element["kind"]) is not None
        return cls._is_code_object(element) and _members_of(
            (element.get("identity") or {}).get("object_type")) is not None

    def _header_object(self, node_id: str) -> str:
        """A header row, its +/-, or a function's group heading stands for its
        object: right-click and drill act on the object, and a click selects it."""
        for prefix in (_HEADER, _TOGGLE, _LINKS, _RELATIONS, _NEIGHBOURS,
                       *(group for group, _, _ in _PARAMETER_GROUPS)):
            if node_id.startswith(prefix) and node_id in self._reading.lineage_ids:
                return node_id[len(prefix):]
        return node_id

    def _toggle_connections(self, element_id: str, key: str) -> None:
        """Toggle a drawn object's existing map visibility option: its object's state."""
        self._toggle_state(key, element_id, element_id)

    def _toggle_open(self, element_id: str) -> None:
        """Show or hide a drawn table's or view's columns: tables by name, others by node."""
        element = next(n for n, _ in self._reading._schema_scope()[0] if n["id"] == element_id)
        self._toggle_state("opened", element_id, str(element.get("table") or element_id))

    def _schema_row(self, element: dict[str, Any], row: Any) -> DatabaseTable | None:
        """The schema read's table for a table in the map's schema: its keys are known there.

        A table outside the map's schema, and every view, has none here.
        """
        if row is not None:
            return row
        identity = element.get("identity") or {}
        if (identity.get("schema") != self.subject["schema"]
                or identity.get("object_type") != "table"):
            return None
        return self._database.table(str(identity.get("name")))

    def _column_lineage(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                        openable: list[dict[str, Any]], expanded: set[str],
                        rows: dict[str, Any]) -> dict[str, Any] | None:
        """Draw the expanded tables' and views' column rows, and the edges that reach them.

        Read once per projection through the governed read
        (``code.f_object_map_column_lineage``) for every drawn table and view, and
        never kept. Each #1425 derivation path from a column to the next column
        is drawn when either end is expanded; each end attaches to its row, or to
        its object's box when that object is collapsed. Level 1 (column flow)
        hides the transforms between, level 2 (derivation detail) draws them, and
        a transform inside a collapsed object stays hidden. Foreign keys are drawn
        per column pair the same way. A selected row, transform or edge is
        marked -- upstream, downstream, the rest subdued -- and described in the
        details; the answer is None when the selection is none of these.
        """
        identities = {element["id"]: self._opened_identity(element) for element in openable}
        selected_member = (int(self._selected[3:]) if self._selected
                           and self._selected.startswith("db:")
                           and self._selected[3:].isdigit() else None)
        read = self._control.object_map_column_lineage(
            self.subject["catalog"], self._database_provider,
            list(identities.values()), selected_member)
        owner_of = {identity: element_id for element_id, identity in identities.items()}
        # Database objects only: a Python class or function (#1461) has no schema identity.
        drawn_owner = {self._opened_identity(n): n["id"] for n in nodes
                       if (n.get("identity") or {}).get("object_type") and not _python_object(n)}
        columns: dict[str, dict[str, Any]] = {}
        display: dict[str, str] = {}
        member_of: dict[tuple[str, str], str] = {}
        names: dict[str, str] = {}
        for column in read.get("columns") or []:
            owner = owner_of.get((column["schema"], column["name"], column["object_type"]))
            if owner is None:
                continue
            member_of[(owner, column["column"])] = column["id"]
            names[column["id"]] = f"{column['schema']}.{column['name']}.{column['column']}"
            display[column["id"]] = column["id"] if owner in expanded else owner
            if owner not in expanded:
                continue
            # Its keys are its table's own answer (#1441); a table this map holds no
            # catalog read of -- outside the schema, or a view -- knows none.
            table = rows.get(owner)
            keys = table.column_keys() if table is not None else _NO_COLUMN_KEYS
            data_type = _column_type(table, column["column"], column["data_type"])
            columns[column["id"]] = {
                "id": column["id"], "kind": "column", "parent": owner,
                "label": column["column"],
                "column": column["column"], "data_type": data_type,
                "type_category": data_type_category(data_type),
                "ordinal": column["ordinal"],
                **({"mode": column["mode"]} if column.get("mode") else {}),
                # A column of a function's returned result (#1481): no parameter.
                **({"member_kind": _RETURN} if column.get("member_kind") == _RETURN else {}),
                **{key: column["column"] in held for key, held in keys.items()},
            }
            self._reading.member_identities[column["id"]] = {
                "schema": column["schema"], "object": column["name"],
                "object_type": column["object_type"], "column": column["column"]}
        groups = self._parameter_groups(columns, identities)
        detail = self._focus.get("lineage") == _DERIVATION_DETAIL
        transforms = {
            one["id"]: {
                "id": one["id"], "kind": "transform", "role": one["role"],
                "label": _transform_label(one["role"], one["expression"], one["key"]),
                "expression": one["expression"], "key": one["key"],
                "owner": f"{one['schema']}.{one['name']}",
                "within": drawn_owner.get((one["schema"], one["name"], one["object_type"])),
            } for one in read.get("transforms") or []
        }
        shown = {key for key, one in transforms.items()
                 if detail and (one["within"] is None or one["within"] in expanded)
                 and _transforms_anything(one["role"], one["expression"])}
        drawn_edges = self._derivation_edges(read.get("edges") or [], display, columns,
                                             transforms, shown)
        drawn_edges.update(self._foreign_key_edges(edges, rows, identities, expanded,
                                                   display, member_of))
        used = {end for edge in drawn_edges.values() for end in (edge["from"], edge["to"])}
        drawn_transforms = [{k: v for k, v in one.items() if k != "within"}
                            for key, one in transforms.items() if key in shown and key in used]
        nodes.extend(groups)
        nodes.extend(columns.values())
        nodes.extend(drawn_transforms)
        edges.extend(drawn_edges.values())
        names.update({one["id"]: one["expression"] for one in drawn_transforms})
        self._reading.lineage_ids |= (set(columns) | {one["id"] for one in drawn_transforms}
                              | set(drawn_edges) | {one["id"] for one in groups})
        self._reading.column_rows = set(columns)
        if self._selected not in self._reading.lineage_ids:
            return None
        upstream = {one["id"] for one in read.get("upstream") or []}
        downstream = {one["id"] for one in read.get("downstream") or []}
        self._lineage_marks(nodes, edges, upstream, downstream, display)
        return {"details": self._lineage_details(read, columns, transforms, drawn_edges,
                                                 set(display) | used, names),
                "marked": True, "selected": self._selected}

    @staticmethod
    def _parameter_groups(columns: dict[str, dict[str, Any]],
                          identities: dict[str, tuple[str, str, str]]) -> list[dict[str, Any]]:
        """An opened function's rows in their groups (#1426): its inputs under an
        Inputs heading at the top, then its outputs under an Outputs heading.

        The group is the parameter's mode (``parameter_role``), never its name or
        type. Each function's rows are numbered in that order, in their call order
        within a group; a group with no parameters has no heading. Returns the
        heading rows; the parameter rows are renumbered in place.

        An INOUT parameter is in both groups (#1451): its own row under Inputs
        keeps its identity and its lines; under Outputs it is a display row whose
        id is the group's prefix and its own (``outputs:<member>``) and whose
        ``member`` is its own id -- a presentation identifier, never a second
        parameter. ``_header_object`` resolves it to the parameter, as it resolves
        a heading to its function, so every gesture acts on the one parameter.
        Display rows are returned with the headings.
        """
        headings: list[dict[str, Any]] = []
        functions = {owner for owner, (_, _, kind) in identities.items()
                     if _members_of(kind) == "parameters"}
        for owner in sorted(functions):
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
                for one in members:
                    ordinal += 1
                    if one["id"] in placed:
                        headings.append({**one, "id": f"{prefix}{one['id']}", "member": one["id"],
                                         "ordinal": ordinal})
                        continue
                    placed.add(one["id"])
                    one["ordinal"] = ordinal
        return headings

    # -- a column's focused lineage (#1426) ------------------------------------

    def _read_column_focus(self, column: str, depth: int | None = _COLUMN_FOCUS_DEPTH,
                           kinds: tuple[str, ...] = ("column",)) -> dict[str, Any]:
        """A member's lineage to ``depth`` -- the map's depth unless given, all of it
        for None (#1429) -- by the governed read; with its label.

        Raises:
            AppError: When the map cannot read the index, or the node is no
                indexed member of ``kinds``.
        """
        member = column[len("db:"):] if column.startswith("db:") else ""
        if self._control is None or not member.isdigit():
            raise AppError("This map can focus only an indexed column's lineage.")
        read = dict(self._control.object_map_column_focus(int(member), depth))
        start = next((one for one in read.get("nodes") or [] if one["id"] == column), None)
        if start is None or start["member_kind"] not in kinds:
            raise AppError("The index holds no column for this node.")
        read["label"] = f"{start['schema']}.{start['object']}.{start['name']}"
        return read

    def _focus_marks(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                     selected: str | None) -> None:
        """The focused lineage marked as every map screen marks (#1466): nothing
        unless selected; a selected column, transform or line its upstream and
        downstream over the lines drawn (``_lineage_marks``); a selected object its
        genealogy (``_marked``)."""
        if selected is None or selected not in self._reading.lineage_ids:
            self._marked(nodes, edges)
            return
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
        self._lineage_marks(nodes, edges, upstream, downstream, {})

    def _focus_details(self, selected: str, columns: dict[str, dict[str, Any]],
                       transforms: dict[str, dict[str, Any]],
                       edges: list[dict[str, Any]]) -> dict[str, Any]:
        """What is selected on the focused lineage: a transform or line states its
        full expression and evidence."""
        names = {**{key: f"{one['owner']}.{one['column']}" for key, one in columns.items()},
                 **{key: one["label"] for key, one in transforms.items()}}
        edge = next((e for e in edges if e["id"] == selected), None)
        if selected in columns:
            column = columns[selected]
            rows: list[list[Any]] = [["Column", column["column"]], ["Type", column["data_type"]],
                                     ["Object", column["owner"]], ["Depth", column["depth"]]]
        elif selected in transforms:
            one = transforms[selected]
            rows = [["Transform", one["label"]], ["Expression", one["expression"]],
                    ["Object", one["owner"]], ["Depth", one["depth"]]]
            for line in edges:
                if selected in (line["source"], line["target"]):
                    rows.extend(_evidence_rows(line))
        elif edge is not None:
            rows = [["Relationship", edge.get("reference_kind") or edge["kind"]],
                    ["Source", names.get(edge["source"], edge["source"])],
                    ["Target", names.get(edge["target"], edge["target"])]]
            rows.extend(["Expression", transforms[end]["expression"]]
                        for end in (edge["source"], edge["target"]) if end in transforms)
            rows.extend(_evidence_rows(edge))
        else:
            box = next((b for b in self._reading._focus_boxes() if b["id"] == selected), {})
            rows = [["Object", box.get("label", selected)]]
        rows.append(["Lineage", f"{sum(1 for c in columns.values() if c['upstream'])} upstream, "
                                f"{sum(1 for c in columns.values() if c['downstream'])} downstream "
                                "columns in its lineage"])
        return {"rows": rows}

    def _opened_identity(self, element: dict[str, Any]) -> tuple[str, str, str]:
        """(schema, name, object_type) of a drawn table or view, as the index names it."""
        identity = element.get("identity") or {}
        if identity:
            return (str(identity["schema"]), str(identity["name"]), str(identity["object_type"]))
        return (self.subject["schema"], str(element.get("table") or element["label"]),
                str(element["kind"]))

    @staticmethod
    def _derivation_edges(raw: list[dict[str, Any]], display: dict[str, str],
                          columns: dict[str, Any], transforms: dict[str, Any],
                          shown: set[str]) -> dict[str, dict[str, Any]]:
        """Each derivation path between two columns, its ends where they are drawn.

        Computed from the read, never stored: from every column follow
        derivations through transforms to the first column reached. A path is
        drawn when either end column is a row; its ends attach to their rows or
        their objects' boxes, its shown transforms stay, and the hidden ones are
        kept as what it runs through. An edge is named by the underlying pair it
        joins, so edges converging on one collapsed box stay distinct.
        """
        onward: dict[str, list[dict[str, Any]]] = {}
        for edge in raw:
            onward.setdefault(edge["source"], []).append(edge)
        drawn: dict[str, dict[str, Any]] = {}
        for start in display:
            stack: list[tuple[str, tuple[str, ...], tuple[dict[str, Any], ...]]] = [
                (start, (start,), ())]
            while stack:
                node, path, hops = stack.pop()
                for edge in onward.get(node, ()):
                    target = edge["target"]
                    if target in display:
                        if start in columns or target in columns:
                            ObjectMap._path_segments(drawn, path + (target,), hops + (edge,),
                                                     display, shown)
                    elif target in transforms and target not in path:
                        stack.append((target, path + (target,), hops + (edge,)))
        return drawn

    @staticmethod
    def _path_segments(drawn: dict[str, dict[str, Any]], path: tuple[str, ...],
                       hops: tuple[dict[str, Any], ...], display: dict[str, str],
                       shown: set[str]) -> None:
        """One derivation path's edges: between its two ends and the transforms shown on it.

        Two neighbours on the path keep their own derivation (and its evidence);
        a gap over hidden transforms is a column flow through them.
        """
        kept = [at for at, node in enumerate(path)
                if at in (0, len(path) - 1) or node in shown]
        for first, second in zip(kept, kept[1:]):
            start, end = path[first], path[second]
            source, target = display.get(start, start), display.get(end, end)
            if source == target:
                continue
            if second == first + 1:
                hop = hops[first]
                drawn.setdefault(hop["id"], {**hop, "kind": "derivation",
                                             "reference_kind": hop["kind"], "source": source,
                                             "target": target, "from": start, "to": end})
                continue
            edge_id = f"{_COLUMN_FLOW_EDGE}{start}:{end}"
            flow = drawn.setdefault(edge_id, {"id": edge_id, "kind": "derivation",
                                              "source": source, "target": target,
                                              "from": start, "to": end, "via": []})
            flow["via"] = sorted(set(flow["via"]) | set(path[first + 1:second]))

    @staticmethod
    def _foreign_key_edges(edges: list[dict[str, Any]], rows: dict[str, Any],
                           identities: dict[str, tuple[str, str, str]], expanded: set[str],
                           display: dict[str, str],
                           member_of: dict[tuple[str, str], str]) -> dict[str, dict[str, Any]]:
        """A foreign key with an expanded end, drawn per column pair instead of per object.

        Only keys the schema read holds (tables in the map's schema) are known by
        column; each end attaches to its row, or to its object's box when that
        object is collapsed. Both ends collapsed: the object-level key stays.
        """
        by_identity = {identity: element_id for element_id, identity in identities.items()}
        ends = {edge["id"] for edge in edges}
        drawn: dict[str, dict[str, Any]] = {}
        replaced: set[tuple[str, str]] = set()
        for source, row in rows.items():
            if row is None or source not in identities:
                continue
            for index, key in enumerate(row.foreign_keys):
                target = by_identity.get((key.referenced_schema, key.referenced_table, "table"))
                if target is None:
                    outside = f"{_EXTERNAL}{key.referenced_schema}.{key.referenced_table}"
                    target = outside if any(edge["target"] == outside for edge in edges) else None
                if target is None or (source not in expanded and target not in expanded):
                    continue
                replaced |= {(source, target), (target, source)}
                for pair, (column, referenced) in enumerate(zip(key.columns, key.referenced_columns)):
                    start = member_of.get((source, column), source)
                    end = member_of.get((target, referenced), target)
                    edge_id = f"{_FK_COLUMN_EDGE}{source}:{key.name}:{index}:{pair}"
                    if edge_id in ends:
                        continue
                    drawn[edge_id] = {
                        "id": edge_id, "kind": "foreign_key",
                        "source": display.get(start, start), "target": display.get(end, end),
                        "from": start, "to": end, "constraint": key.name,
                        "columns": [column], "referenced_columns": [referenced]}
        edges[:] = [edge for edge in edges if not (
            edge["kind"] == "foreign_key" and (edge["source"], edge["target"]) in replaced)]
        return drawn

    def _lineage_marks(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                       upstream: set[str], downstream: set[str],
                       display: dict[str, str]) -> None:
        """Upstream and downstream of the selection marked; everything else subdued.

        A collapsed box is marked for the columns it holds; an edge by the
        underlying pair it joins.
        """
        selected = self._selected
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
        joined = _line_columns(nodes, chosen_edge, display)
        lit: set[str] = set()
        for node in nodes:
            if node["kind"] in _BOX_PARTS:
                node["highlight"] = []
                continue
            # A display row is marked as the parameter it stands for (#1451).
            own = node.get("member", node["id"])
            node["highlight"] = (["focus"] if own == selected or own in joined else
                                 ["upstream"] if own in shown_up else
                                 ["downstream"] if own in shown_down else [])
            if node["highlight"] and node.get("parent"):
                lit.add(node["parent"])
        _mark_holding_objects(nodes, lit, selected)
        for node in nodes:
            # An object holding a lit column is not subdued: its rows would be too.
            if not node["highlight"] and node["kind"] not in _BOX_PARTS and node["id"] not in lit:
                node["highlight"] = ["subdued"]
        for edge in edges:
            start = edge.get("from", edge["source"])
            end = edge.get("to", edge["target"])
            edge["highlight"] = (["focus"] if edge["id"] == selected else
                                 ["upstream"] if start in upstream and end in before else
                                 ["downstream"] if start in after and end in downstream
                                 else ["subdued"])

    def _lineage_details(self, read: dict[str, Any], columns: dict[str, Any],
                         transforms: dict[str, Any], drawn_edges: dict[str, dict[str, Any]],
                         drawn: set[str], names: dict[str, str]) -> dict[str, Any]:
        """What is selected, and how much of its lineage lies beyond the map (decision (e))."""
        selected = self._selected
        if selected in columns:
            column = columns[selected]
            rows: list[list[Any]] = [["Column", column["column"]], ["Type", column["data_type"]]]
            keys = [key.replace("_", " ") for key in ("primary_key", "foreign_key", "unique")
                    if column.get(key)]
            if keys:
                rows.append(["Keys", ", ".join(keys)])
        elif selected in transforms:
            one = transforms[selected]
            rows = [["Transform", one["key"]], ["Role", one["role"]],
                    ["Expression", one["expression"]], ["Object", one["owner"]]]
        else:
            edge = drawn_edges[selected]
            relationship = (edge["kind"] if edge["kind"] == "foreign_key"
                            else edge.get("reference_kind") or "column flow")
            rows = [["Relationship", relationship],
                    ["Source", names.get(edge["from"], edge["from"])],
                    ["Target", names.get(edge["to"], edge["to"])]]
            if edge["kind"] == "foreign_key":
                rows.append(["Constraint", edge["constraint"]])
                return {"rows": rows}
            if edge.get("via"):
                rows.append(["Through", "; ".join(transforms[one]["expression"]
                                                  for one in edge["via"] if one in transforms)])
            for evidence in edge.get("evidence") or []:
                rows.append(["Evidence", f"{evidence['fact_source']} · {evidence['resolution']}"
                                         f" · {evidence['evidence']}"])
        for direction in ("upstream", "downstream"):
            reached = read.get(direction) or []
            beyond = [one for one in reached
                      if one["member_kind"] == "column" and one["id"] not in drawn]
            objects = {(one["schema"], one["name"]) for one in beyond}
            rows.append([direction.capitalize(),
                         f"{sum(1 for one in reached if one['id'] in drawn)} on the map; "
                         f"{len(beyond)} columns in {len(objects)} objects beyond it"])
        return {"rows": rows}
