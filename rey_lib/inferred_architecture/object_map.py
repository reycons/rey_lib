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

from typing import Any, Final

from rey_lib.db.database_objects import DatabaseSchema, DatabaseSchemaIdentity
from rey_lib.errors.error_utils import AppError, ConfigError
from rey_lib.inferred_architecture.architecture_objects import (
    ArchitectureArea, ArchitectureObject,
)
from rey_lib.inferred_architecture.map_objects import (
    BaseMapObject, MapColumn, MapDatabaseMember, MapFile, MapFunction, MapParameter,
    MapProcedure, MapTable, MapViewObject,
)
from rey_lib.inferred_architecture.map_relationship import MapRelationship
from rey_lib.inferred_architecture.readings import (
    CLAIM_NODE_TYPE, DATA_FLOW_PROJECTION, FLOW_PROJECTION, OBJECT_PROJECTION, SCHEMA_PROJECTION,
    STRUCTURE_PROJECTION, FlowReading,
    ObjectReading,
    ReadingCommon, _AREA, _CLAIM, _TABLE,
)
from rey_lib.presentation.map_layout import MapLayout, MapLayoutScope
from rey_lib.repository_map.index_object import (
    CODE_SYMBOL, IndexIdentity, IndexMethod, IndexObject,
)
from rey_lib.repository_map.indexed_database_object import (
    IndexedDatabaseMember, IndexedDatabaseObject,
)

__all__ = ["CLAIM_NODE_TYPE", "DATA_FLOW_PROJECTION", "FLOW_PROJECTION", "OBJECT_PROJECTION",
           "STRUCTURE_PROJECTION",
           "SCHEMA_PROJECTION", "ObjectMap"]



#: Each focus list naming objects by their per-object state (#1488), and the published
#: operations of an object it names that read and set that state (#1482 D5). The focus
#: keeps the list's order and its names exactly as given; the object holds the state.
_OBJECT_STATE: Final = {
    "opened": (lambda held: held.is_open, BaseMapObject.set_open),
    "hidden_connections": (lambda held: held.are_column_connections_hidden,
                           BaseMapObject.set_column_connections_hidden),
    "hidden_relationships": (lambda held: held.are_relationship_connections_hidden,
                             BaseMapObject.set_relationship_connections_hidden),
    "shown_neighbours": (lambda held: held.are_neighbours_shown,
                         BaseMapObject.set_neighbours_shown),
    # Selective expansion (#1903): what an open container shows on its own.
    "revealed": (lambda held: held.is_revealed, BaseMapObject.set_revealed)}
#: The live database extensions: an object of one of their index types is read
#: from its schema's live listing (#1488 C); every other indexed type is held as
#: its indexed reference.
_LIVE_EXTENSIONS: Final = (MapTable, MapViewObject, MapProcedure, MapFunction)


class ObjectMap:
    """One map subject, read, held live, focused and projected.

    It states no presentation (#1215): its governed subject's presentation is
    resolved by Projection.for_subject.
    """

    def __init__(self, subject: dict[str, Any], projection_kind: str,
                 read: dict[str, Any] | DatabaseSchema, *, control: Any = None,
                 index_installation: str = "", database_provider: str = "",
                 connection: Any = None, layout_control: Any = None) -> None:
        """Hold what was read. Use ``for_architecture`` or ``for_schema``.

        A schema map's read is the ``DatabaseSchema`` itself (#1441): its tables,
        views and routines as the database domain's own objects, never their
        serialization. Every other reading's read is its governed reads' rows.

        The fixed context -- the Control, the index installation, the database
        provider and the two connections -- is given here and never assigned later
        (#1482 D7): each reading receives its part when it opens; a different context
        is a new map. The factories give a map all it reads by; a map constructed
        without them reads nothing through them. ``layout_control`` is the Control its
        arrangements persist through (#1492): given, the map holds its MapLayout for its
        lifetime; absent, it has no layout persistence and projects no layout.
        """
        self.subject = dict(subject)
        self.projection_kind = projection_kind
        #: The mapped objects this map retains (#1488): one per canonical identity --
        #: a database object's whole identity, its signature included; a code
        #: object's published identity -- each holding its own mapping state.
        self._objects: dict[Any, BaseMapObject] = {}
        #: The relationships this map retains (#1491 Q4): one per canonical identity,
        #: for as long as the map exists. Never a read's result: those are read again.
        self._relationships: dict[tuple[Any, ...], MapRelationship] = {}
        #: The files this map retains (#1493): one per configured identity.
        self._files: dict[tuple[str, str], MapFile] = {}
        #: Each name the map draws or a focus names an object by -- a schema table's
        #: name, a drawn node id -- to that object's key: one object, many names.
        self._drawn: dict[str, Any] = {}
        #: The focus lists of _OBJECT_STATE as the Map sequences them: each entry its
        #: object's key and the name it was given by, in the order given.
        self._sequence: dict[str, list[tuple[Any, Any]]] = {}
        #: Each schema's live listing this map has read, its own schema's first.
        self._listings: dict[str, DatabaseSchema] = {}
        #: The live connection a schema map lists another schema through (#1488 C).
        self._connection: Any = connection
        self._schema: DatabaseSchema | None = (
            read if projection_kind == SCHEMA_PROJECTION and isinstance(read, DatabaseSchema) else None)
        # A code object's physical map (#1638) is identified by its code symbol alone and
        # reads no schema; every other schema map reads its DatabaseSchema.
        if projection_kind == SCHEMA_PROJECTION and self._schema is None \
                and self.subject.get("code_symbol_id") is None:
            raise ConfigError("A schema map reads its schema as a DatabaseSchema.")
        if self._schema is not None:
            self._hold_schema(self._schema)
        self._read: dict[str, Any] = read if isinstance(read, dict) else {}
        if projection_kind in (OBJECT_PROJECTION, STRUCTURE_PROJECTION):
            self._hold_architecture()
        #: The readings this one object holds (#1304): the active one is
        #: ``projection_kind``; ``focus(reading=...)`` moves between them. An
        #: architecture map read with its flows holds the flow reading too; every
        #: architecture map holds its Data Flow reading (#1642).
        # An architecture map opened on the code index's structure (#1773) holds the Data
        # Flow reading beside it, as an Object map does.
        architecture = projection_kind in (OBJECT_PROJECTION, STRUCTURE_PROJECTION)
        # A reading is offered where its reads are (#1826): Data Flow where the architecture's
        # claims were read -- never empty on a map of no architecture, such as an application's.
        self._readings: tuple[str, ...] = (projection_kind,) + (
            (DATA_FLOW_PROJECTION,) if architecture and "claims" in read else ()) + (
            (FLOW_PROJECTION,) if architecture and "flows" in read else ())
        #: The selected node (#1099), which a click sets and the projection
        #: highlights. None when nothing is selected.
        self._selected: str | None = None
        #: The runtime's shared Control: every index read is its governed read (#1360).
        self._control: Any = control
        self._index_installation = index_installation
        self._database_provider = database_provider
        #: Its arrangements (#1492): held, edited, saved and loaded by its MapLayout;
        #: None for a map with no layout persistence.
        self._layout: MapLayout | None = (
            MapLayout(layout_control, self.subject) if layout_control is not None else None)
        #: The readings this map has opened (#1490), by kind: each owns its own screen
        #: state and keeps it while inactive; the active one is ``projection_kind``.
        self._kept: dict[str, Any] = {}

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
        """The active reading: the one ``projection_kind`` names, opened by this map the
        first time it is used -- once the map's context (its Control, its index
        installation and provider) is complete."""
        if self.projection_kind not in self._kept:
            self._open_reading(self.projection_kind)
        return self._kept[self.projection_kind]

    def _open_reading(self, kind: str) -> None:
        """Open the reading of ``kind`` on this map, active, handing it the map's fixed
        context by reference (#1482 C3 A); it opens on its own opening screen."""
        self._kept[kind] = ReadingCommon.of(kind)(
            self, subject=self.subject, control=self._control,
            read={name: self._read[name] for name in ReadingCommon.of(kind).READS
                  if name in self._read},
            database=self._schema, index_installation=self._index_installation,
            database_provider=self._database_provider)
        self.projection_kind = kind

    # -- the mapped objects this map retains (#1488) -----------------------------

    @property
    def _focus(self) -> dict[str, Any]:
        """The focus as every caller reads it: the active reading's own screen, and each
        _OBJECT_STATE list the map holds -- its order and its names exactly as given, so
        commands and saved-layout keys are unchanged. Read only: a reading sets its
        screen, the lists are set through hold_lists."""
        return {**self._reading.screen,
                **{key: [name for _, name in entries] for key, entries in self._sequence.items()}}

    @property
    def selected(self) -> str | None:
        """The one selection (#1099): what a click selected; None for nothing."""
        return self._selected

    @property
    def current_focus(self) -> dict[str, Any]:
        """The focus as it stands (#1545): the active reading's screen with the object-state
        lists the map holds -- a copy."""
        return dict(self._focus)

    def holds_object(self, name: Any) -> bool:
        """Whether a drawn node or a focus list names an object this map holds."""
        return str(name) in self._drawn

    def listed(self, key: str) -> list[Any]:
        """The names of the objects an _OBJECT_STATE list names, in the order given."""
        return [name for _, name in self._sequence.get(key, [])]

    def hold_lists(self, lists: dict[str, list[Any]]) -> None:
        """Hold the _OBJECT_STATE lists a focus names: the map's sequence of the objects
        they name, in the order and by the names given, and each object's state set
        from them; a list not given is not held.

        Raises:
            ConfigError: When a key is no object-state list, or a list names no object
                this map holds -- nothing changes then.
        """
        unknown = sorted(set(lists) - set(_OBJECT_STATE))
        if unknown:
            raise ConfigError(f"The map holds no object-state list {unknown}.")
        sequence = {key: [(self._named(name), name) for name in names or []]
                    for key, names in lists.items()}
        self._sequence = sequence
        for held in self._objects.values():
            for _, setter in _OBJECT_STATE.values():
                setter(held, False)
        for key, entries in sequence.items():
            for named, _ in entries:
                _OBJECT_STATE[key][1](self._objects[named], True)

    def hold_relationship(self, relationship: MapRelationship) -> MapRelationship:
        """The one relationship of ``relationship``'s identity: the one held, or this
        one, now held (#1491 Q4)."""
        return self._relationships.setdefault(relationship.identity, relationship)

    def relationship(self, identity: tuple[Any, ...]) -> MapRelationship | None:
        """The relationship this map holds by ``identity``; None when it holds none."""
        return self._relationships.get(identity)

    def hold_member(self, member: IndexedDatabaseMember) -> BaseMapObject:
        """The one canonical map object of a published member (#1491 Q6, #1698): the live
        member its node names (name_member) -- a MapColumn, a MapParameter -- retaining
        ``member`` as its published metadata; where there is none, the MapDatabaseMember
        of ``member``, held by its published node. The one already held is kept."""
        named = self._drawn.get(member.node)
        held = self._objects.get(named) if named is not None else None
        if held is None:
            held = BaseMapObject.of(member)
            self._objects[held.map_identity] = held
            self._drawn[member.node] = held.map_identity
        elif not isinstance(held, MapDatabaseMember):
            held.retain_published(member)
        return held

    def member(self, node: str) -> IndexedDatabaseMember | None:
        """The published member a node names, as its one canonical map object retains it
        (#1698): a live member's retained metadata, a MapDatabaseMember itself; None when
        the node names no member."""
        named = self._drawn.get(str(node))
        return getattr(self._objects.get(named), "published", None) if named is not None else None

    def name_member(self, node: str, owner: tuple[str, ...], name: str) -> bool:
        """Resolve a published index node for a member (``db:N``) to its one map object
        (#1678, #1695): the member ``name`` the held object whose map identity is
        ``owner`` holds -- a table's or view's MapColumn, a routine's MapParameter
        (#1696) -- named by the node as
        hold_method names a method row. The one member-naming path. Returns whether the
        map holds that member; a node it does not stays only its published member."""
        identity = (*owner, name)
        if not isinstance(self._objects.get(identity), BaseMapObject):
            return False
        # A node held as a MapDatabaseMember before its live owner was is the live member
        # now: the one canonical object, never two (#1698).
        previous = self._drawn.get(str(node))
        if previous != identity and isinstance(self._objects.get(previous), MapDatabaseMember):
            del self._objects[previous]
        self._drawn[str(node)] = identity
        return True

    def column_at(self, schema: str, table: str, name: str) -> MapColumn | None:
        """The held column ``name`` of table ``schema.table``, as a foreign key names its
        ends; None when the map holds no such column."""
        held = self._objects.get((schema, table, MapTable.INDEX_OBJECT_TYPE, "", name))
        return held if isinstance(held, MapColumn) else None

    def ends(self, relationship: MapRelationship) -> tuple[Any, Any]:
        """The map objects a relationship joins (#1678): a column pair of a foreign key its
        two MapColumns, a lineage step the objects its published nodes resolve to, an
        architecture relationship or area link (#1699) the logical objects or areas its
        canonical identities name, an argument pass (#1700) the input or local variable
        and the parameter it joins; an end the map holds no object for is None."""
        def resolve(end: Any) -> Any:
            held = self._drawn.get(str(end))
            if held is not None:
                return self._objects.get(held)
            if end in self._objects:
                return self._objects[end]
            return self.column_at(*end) if isinstance(end, tuple) and len(end) == 3 else None
        return resolve(relationship.source), resolve(relationship.target)

    def relationships_of(self, held: BaseMapObject, kind: str) -> tuple[MapRelationship, ...]:
        """The held relationships of ``kind`` that ``held`` is an end of (#1678)."""
        return tuple(one for one in self._relationships.values()
                     if one.KIND == kind and held in self.ends(one))

    def hold_object(self, held: BaseMapObject, *names: str) -> BaseMapObject:
        """The one map object of ``held``'s map identity (#1700): the one held, or
        ``held``, now held -- named by each of ``names``, the rows a reading draws it as."""
        kept = self._objects.setdefault(held.map_identity, held)
        for name in names:
            self._drawn[str(name)] = kept.map_identity
        return kept

    def hold_file(self, file: MapFile) -> MapFile:
        """The one file of ``file``'s configured identity: the one held, or this one,
        now held (#1493)."""
        return self._files.setdefault(file.map_identity, file)

    def object_named(self, name: Any) -> BaseMapObject:
        """The retained object a drawn node or a focus list names -- the map's own.

        Raises:
            ConfigError: When the name is no object this map holds.
        """
        return self._objects[self._named(name)]

    def _named(self, name: Any) -> Any:
        """The key of the object a focus list or a drawn node names.

        Raises:
            ConfigError: When the name is no object this map holds.
        """
        if str(name) not in self._drawn:
            raise ConfigError(f"This map holds no object {name!r}.")
        return self._drawn[str(name)]

    def flagged(self, key: str) -> set[str]:
        """Every name of every object whose state ``key`` names (ruling F: one
        object's state applies wherever it is drawn)."""
        state = _OBJECT_STATE[key][0]
        return {name for name, held in self._drawn.items() if state(self._objects[held])}

    def _toggle_state(self, key: str, element_id: str, name: str) -> None:
        """Turn one drawn object's ``key`` state off where it is on -- every entry
        naming that object leaves the list -- or on, appended by ``name``."""
        held = self._named(element_id)
        entries = self._sequence.get(key, [])
        kept = [entry for entry in entries if entry[0] != held]
        entries = kept if len(kept) != len(entries) else entries + [(held, name)]
        lists = {one: self.listed(one) for one in self._sequence if one != key}
        if entries or key == "opened":
            lists[key] = [one for _, one in entries]
        self.hold_lists(lists)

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
        key = mapped.map_identity
        if key != requested:
            raise AppError(f"The object read is {key!r}, not the {requested!r} requested.")
        self._objects[key] = mapped
        # The members an object declares it contains are map objects it holds -- a table's
        # or view's columns (#1678), a routine's parameters (#1696): each held once, by
        # its own map identity.
        members = getattr(mapped, "MEMBERS", None)
        held_members = getattr(mapped, members, None) if members else None
        # members that are not available (None) are not an empty set: none is held for them
        for member in held_members if held_members is not None else ():
            if isinstance(member, BaseMapObject):
                self._objects.setdefault(member.map_identity, member)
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

    def _hold_architecture(self) -> None:
        """The published architecture's areas and logical objects as mapped objects
        (#1633): one per canonical identity, each named by the node its reading draws it
        as. An area holds its placements; an object its own facts.

        Raises:
            AppError: When a read lacks a published fact an area or object owns.
        """
        placements = self._read.get("placements", [])
        for row in self._read.get("areas", []):
            area = ArchitectureArea.from_rows(row, placements)
            self._register(area.identity, area)
            self._drawn[f"{_AREA}{area.area_id}"] = area.identity
        for row in self._read.get("claims", []):
            logical = ArchitectureObject.from_row(row)
            self._register(logical.identity, logical)
            self._drawn[f"{_CLAIM}{logical.object_id}"] = logical.identity

    @property
    def lists_schemas(self) -> bool:
        """Whether this map can list another schema's objects (#1668): it holds a live
        connection to read them through."""
        return self._connection is not None

    def _listing(self, schema: str) -> DatabaseSchema:
        """The live listing of ``schema``: the map's own, or read once through the
        live connection (#1488 C) -- a failed read stays a failure.

        Raises:
            AppError: When this map holds no live connection to list another schema.
        """
        if schema not in self._listings:
            if self._connection is None:
                raise AppError(f"This map has no live connection to list schema {schema!r}.")
            self._hold_schema(DatabaseSchema.read(
                self._connection.handle(),
                DatabaseSchemaIdentity(connection=self._connection.name,
                                       catalog=self.subject["catalog"], schema=schema)))
        return self._listings[schema]

    def hold_node(self, node: dict[str, Any], *also: str) -> None:
        """The mapped object a drawn node names, held and named by the node's id
        (and ``also``): a Python object from the published symbol the read states for it
        (IndexObject.from_row), else through IndexObject.read; a database object
        from its schema's live listing where its type is a live one and the listing
        holds it, else as its indexed reference.

        Raises:
            AppError: When a symbol is not published, the read states no symbol id for a
                Python node, a node names neither a symbol nor a database object, or a
                listing holds more than one object of the identity.
        """
        identity = node.get("identity") or {}
        # The read names a code symbol by its dotted identity, a database object by
        # its schema and name (#1461): which canonical subject it is read as.
        if identity.get("dotted_identity"):
            # The symbol's id as the context read publishes it (#1482 C1), never read
            # out of the drawn id.
            if identity.get("code_symbol_id") is None:
                raise AppError(f"The context read states no code_symbol_id for {node['id']!r}.")
            symbol = int(identity["code_symbol_id"])
            requested: Any = IndexIdentity(CODE_SYMBOL, symbol)
            if requested not in self._objects:
                # The published symbol the context read states for the node (#1840) --
                # code.f_index_object's facts, as it states a member's (#1561) -- built from
                # the read, never read again one object at a time; a node no read states it
                # for is read by its id.
                published = node.get("index_object")
                read = (IndexObject.from_row(published) if published
                        else IndexObject.read(self._control, symbol))
                if read is None:
                    raise AppError(f"The index publishes no symbol {symbol}.")
                self._register(requested, read)
        elif identity.get("object_type"):
            requested = (str(identity["schema"]), str(identity["name"]),
                         str(identity["object_type"]), str(identity.get("signature") or ""))
            if requested not in self._objects:
                self._register(requested, self._database_object(*requested))
        else:
            # The governed read names every node by a symbol or a database object; a node
            # naming neither has no subject to hold (#1482 V7) -- refused, never skipped.
            raise AppError(f"The context read names no subject for node {node['id']!r}.")
        for name in (str(node["id"]), *also):
            self._drawn[name] = requested

    def hold_method(self, row: dict[str, Any], owner: int) -> bool:
        """A class's member row, held as its own mapped object (#1561) where the index
        publishes the member as a method -- built from the published symbol the context
        read states in the row (code.f_index_object's facts), never read again one member
        at a time; named by the row's id. A member of any other published type is not
        held: its row is drawn as before (#1562). Returns whether it is held.

        Raises:
            AppError: When the read states no symbol id for the row, or publishes the
                member as owned by no class ``owner``.
        """
        if row.get("code_symbol_id") is None:
            raise AppError(f"The context read states no code_symbol_id for member {row['id']!r}.")
        requested = IndexIdentity(CODE_SYMBOL, int(row["code_symbol_id"]))
        held = self._objects.get(requested)
        read = held if held is not None else IndexObject.from_row(row)
        # The index decides what the member is; the map never reclassifies it.
        if not isinstance(read, IndexMethod):
            return False
        if read.owner_code_symbol_id != owner:
            raise AppError(f"The index publishes no class {owner} owning member {row['id']!r}.")
        self._register(requested, read)
        self._drawn[str(row["id"])] = requested
        return True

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
        # A code object's map (#1638) has no live database to list: a database object its
        # relationships reach is held as the index's reference.
        if live is not None and self.subject.get("code_symbol_id") is None:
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

    def layout_scope(self) -> MapLayoutScope:
        """The arrangement the map is showing: its active reading and its focus."""
        return MapLayoutScope.of(self.projection_kind, self._focus)

    def _map_layout(self) -> MapLayout:
        """Its MapLayout.

        Raises:
            ConfigError: When the map has no layout persistence.
        """
        if self._layout is None:
            raise ConfigError("This map has no layout persistence connection.")
        return self._layout

    def edit_layout(self, geometry: dict[str, Any], scope: dict[str, Any]) -> None:
        """Hold a reported geometry edit of the arrangement ``scope`` names; only Save
        writes it."""
        layout = self._map_layout()
        layout.edit(geometry, MapLayoutScope.given(scope), self.layout_scope())

    def save(self, scope: dict[str, Any]) -> None:
        """Save the held geometry of the arrangement ``scope`` names."""
        layout = self._map_layout()
        layout.save(MapLayoutScope.given(scope), self.layout_scope())

    def load(self, scope: dict[str, Any]) -> None:
        """Hold the saved arrangement ``scope`` names again (#1426); nothing is written."""
        layout = self._map_layout()
        layout.load(MapLayoutScope.given(scope), self.layout_scope())

    def layout_projection(self) -> dict[str, Any]:
        """Geometry and the exact commands this live map permits."""
        return self._map_layout().projection(self.layout_scope())

    # -- opening ---------------------------------------------------------------

    @classmethod
    def for_architecture(cls, installation: str, control: Any) -> "ObjectMap":
        """The estate's object map: its five reads through the shared Control (#1360).

        Args:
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
        read = {name: [dict(row) for row in readers[name]()] for name in ObjectReading.READS}
        # The estate opens on the code index's structure (#1773): the index is the
        # architecture; the claims are read for the Data Flow reading's areas.
        held = cls({"kind": "inferred_architecture", "installation": installation},
                   STRUCTURE_PROJECTION, read, control=control, layout_control=control)
        return held

    @classmethod
    def for_application(cls, application: str, control: Any) -> "ObjectMap":
        """The selected application's map, with no estate-level navigation (#1826): its code
        structure -- its repository and what it depends on, collapsed until the reader opens them --
        with its input flows beside it as the Flow reading.

        The four flow reads are the shared Control's governed reads (#1360).
        """
        readers = {
            "flows": control.object_map_flows,
            "flow_commands": control.object_map_flow_commands,
            "flow_operations": control.object_map_flow_operations,
            "flow_requests": control.object_map_flow_requests,
        }
        read = {name: [dict(row) for row in readers[name]()] for name in FlowReading.READS}
        read["flows"] = [row for row in read["flows"] if row["entry_repository_key"] == application]
        for name in ("flow_commands", "flow_operations", "flow_requests"):
            read[name] = [row for row in read[name] if row["application_name"] == application]
        held = cls({"kind": "application", "application": application}, STRUCTURE_PROJECTION, read,
                   control=control, layout_control=control)
        held.focus()
        return held

    @classmethod
    def for_schema(cls, connection: Any, catalog: str, schema: str, *,
                   installation: str, control: Any) -> "ObjectMap":
        """One database schema's map, from the canonical database read.

        The schema and its tables are read as the database domain's own objects
        (``DatabaseSchema.read``); the map keeps their serialization to draw.

        Args:
            connection: The shared Connection the subject names, resolved by the
                host; never opened or closed here.
            catalog: The schema's catalog, as the subject names it.
            schema: The schema.
        """
        read = DatabaseSchema.read(
            connection.handle(),
            DatabaseSchemaIdentity(connection=connection.name, catalog=catalog, schema=schema))
        held = cls({"kind": "database_schema", "connection": connection.name,
                    "catalog": catalog, "schema": schema}, SCHEMA_PROJECTION, read,
                   control=control, index_installation=installation,
                   database_provider=str(getattr(connection, "provider", "") or ""),
                   connection=connection, layout_control=control)
        return held

    @classmethod
    def for_code_object(cls, code_symbol_id: int, *, installation: str,
                        control: Any) -> "ObjectMap":
        """A Python object's physical map (#1638): the existing schema map's construction,
        identified by the object's canonical code-symbol identity alone -- no database
        connection, catalog or schema. It opens on the object's context: its members, its
        published relationships and the database objects indexed relationships reach.

        Raises:
            AppError: When the index does not identify exactly one object for the symbol.
        """
        symbol = int(code_symbol_id)
        held = cls({"kind": "database_schema", "code_symbol_id": symbol}, SCHEMA_PROJECTION, {},
                   control=control, index_installation=installation, layout_control=control)
        held.focus(node=f"symbol:{symbol}")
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
        self._reading.selection_moved()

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
            self._reading.selection_moved()
            return
        node_id = str(node_id)
        pressed = self._reading.control_for(node_id)
        if pressed is not None:
            # A header's control (#1426) changes its object's state -- its +/- whether
            # its columns show, the others which of its lines and neighbours show; the
            # selection stays as it was.
            key, element = pressed
            if key == "opened":
                self._toggle_open(element)
            else:
                self._toggle_connections(element, key)
            return
        # A header names its object: a click on it selects that object; a line
        # through a relationship pill (#1477) is its pill's.
        node_id = self._reading.pill_lines.get(node_id, self._reading.object_for(node_id))
        if node_id not in self._reading.lineage_ids and not self._reading.holds(node_id) \
                and not any(e["id"] == node_id for e, _ in self._reading.scope()[1]):
            raise ConfigError(f"The map has no node {node_id!r}.")
        self._selected = node_id
        self._reading.selection_moved()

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
        return self._reading.open(self._reading.object_for(str(node_id or "")))

    def double_click(self, node_id: str) -> dict[str, Any] | None:
        """Drill into the node's map context: the active reading's double-click. A drill
        that leaves this map -- a logical object into its physical map (#1638) -- answers
        the subject it opens; every other drill answers None."""
        return self._reading.double_click(self._reading.object_for(str(node_id or "")))

    def projection(self) -> dict[str, Any]:
        """The focused screen: nodes, edges, the path back, the details, and the
        selected node with the connections it highlights -- beside its subject
        identity (``subject``) and which screen it is (``projection``)."""
        screen = self._reading.project()
        # Each reading decided what its selection highlights, and its presentation
        # drew it (#1545).
        screen.pop("marked", None)
        selected = screen.pop("selected", None)
        return {
            "subject": dict(self.subject),
            "projection": self.projection_kind,
            # Its subject's name and its map type (#1720): stated here, presented by MapPanel.
            "title": self.title(),
            **({"layout": self.layout_projection()} if self._layout is not None else {}),
            # Every reading this one object holds (#1304); the active one is ``projection``.
            "readings": list(self._readings),
            # What each reading reads as on its tab (#1304, #1438): the reading's own label.
            "reading_labels": {one: ReadingCommon.of(one).LABEL for one in self._readings},
            "focus": dict(self._focus),
            "selected": selected,
            "notice": self._reading.notice(screen),
            **screen,
        }

    def title(self) -> dict[str, str]:
        """This map's title (#1720): the name of its actual subject and the type of map it is.

        A code object's map (#1638) names the published object and its published kind -- a
        class's Class Map, a function's Function Map; a schema's map its schema; an
        application's flow charts the application; the estate's architecture its
        installation, with the reading open. The map states both; the shared MapPanel
        presents them the same way for every map.

        Raises:
            AppError: When the index publishes no symbol for a code object's map.
        """
        symbol = self.subject.get("code_symbol_id")
        if symbol is not None:
            held: Any = self._objects.get(IndexIdentity(CODE_SYMBOL, int(symbol)))
            if held is None:
                held = IndexObject.read(self._control, int(symbol))
            if held is None:
                raise AppError(f"The index publishes no symbol {symbol}.")
            return {"name": str(held.name),
                    "map_type": f"{str(held.symbol_kind).replace('_', ' ').capitalize()} Map"}
        name = (self.subject.get("schema") or self.subject.get("application")
                or self.subject.get("installation") or "")
        return {"name": str(name),
                "map_type": ReadingCommon.of(self.projection_kind).LABEL}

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
            "selected": self.selection_in({element["id"] for element in held}
                                           | {edge["id"] for edge, _ in relations}
                                           | ({str(self._selected)} if member else set())),
            **({"selected_member": member} if member else {}),
            "elements": held,
            "relations": [dict(relation) for relation, _ in relations],
        }

    def explain_member(self, node_id: str) -> dict[str, Any] | None:
        """The object an explain gesture names (#1399, #1426, #1836); None when the node
        is none drawn.

        Every drawn object of this running map is explained as itself (#1429, #1925): a
        box, an area, a member row, a transform, a line or a relationship pill's
        relationship becomes the map's selection -- the state its own read answers --
        never its owner or what it opens. What the BFF is handed is :meth:`explain`'s.
        """
        node_id = str(node_id or "")
        # A row standing for another -- an INOUT parameter's Outputs row (#1451) --
        # explains what it stands for, as every other gesture acts on it.
        return self._reading.explain(self._reading.object_for(node_id)) if node_id else None

    def explain(self, node_id: str) -> dict[str, Any] | None:
        """The selection an explain gesture on ``node_id`` hands the BFF's one explain
        path (#1925, #1955): the drawn object, made the map's selection by
        :meth:`explain_member`, named by the subject reference of what this map holds for
        it; None when the node is none drawn or what it draws states no durable identity.
        Every host of an ObjectMap answers explain with this."""
        if self.explain_member(node_id) is None:
            return None
        reference = self._subject_reference(self._reading.object_for(str(node_id)))
        return None if reference is None else {"identity": reference}

    def _subject_reference(self, name: str) -> dict[str, Any] | None:
        """The subject reference of what a drawn node stands for (#1925): a held object's
        own -- a column or parameter given its table or routine, as its owner supplies it
        -- or the held relationship's a line, or the line a pill is drawn on, stands for;
        None where what is drawn states none."""
        name = self._reading.pill_lines.get(name, name)
        node = next((one for one in self.projection()["nodes"] if one["id"] == name), None)
        name = str((node or {}).get("relationship") or name)
        if name in self._drawn:
            held = self._objects.get(self._drawn[name])
            if isinstance(held, (MapColumn, MapParameter)):
                owner = self._objects.get(held.owner)
                return None if owner is None else held.subject_reference(owner.identity)
        else:
            held = self.relationship(self._reading.lines.get(name, ()))
        stated = getattr(held, "subject_reference", None)
        return (stated() if callable(stated) else None) or None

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
        return self._reading.column_lineage(limit)

    def selection_in(self, ids: set[str]) -> str | None:
        """The selection, where it is one of ``ids`` -- the scope it belongs to -- else None."""
        return self._selected if self._selected in ids else None

    def _toggle_connections(self, element_id: str, key: str) -> None:
        """Toggle a drawn object's existing map visibility option: its object's state."""
        self._toggle_state(key, element_id, element_id)

    def _toggle_open(self, element_id: str) -> None:
        """Show or hide a drawn table's or view's columns: tables by name, others by node."""
        self._toggle_state("opened", element_id, self._reading.opened_name(element_id))
