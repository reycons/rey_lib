"""The mapped extensions: one object that is the canonical subject and a map object (#1487).

Each mapped extension inherits its canonical subject and ``BaseMapObject`` --
never a wrapper around the subject, never a second object for it:

    MapTable(DatabaseTable, BaseMapObject)      MapClass(IndexClass, BaseMapObject)
    MapColumn(DatabaseColumn, BaseMapObject)    (#1678: a table's or view's column)
    MapParameter(DatabaseParameter, BaseMapObject)  (#1696: a routine's parameter)
    MapViewObject(DatabaseView, BaseMapObject)  MapCodeFunction(IndexFunction, BaseMapObject)
    MapProcedure(DatabaseProcedure, BaseMapObject)  MapMethod(IndexMethod, BaseMapObject)
    MapFunction(DatabaseFunction, BaseMapObject)    MapProperty(IndexProperty, BaseMapObject)
    MapIndexedDatabaseObject(IndexedDatabaseObject, BaseMapObject)
    MapDatabaseMember(IndexedDatabaseMember, BaseMapObject)  (#1698: a member with no live one)
    MapIndexObject(IndexObject, BaseMapObject)
    MapCodeParameter(IndexParameter, BaseMapObject)  (#1700: an operation's declared input)
    MapReturnSite(IndexReturnSite, BaseMapObject)    (#1700: one of its returns)
    MapLocalVariable(BaseMapObject)  (#1700: a local it assigns, holding its IndexAssignments)
    MapApplication(BaseMapObject)    (#1703: a Flow Charts application, by its repository key)
    MapArchitectureArea(ArchitectureArea, BaseMapObject)    (#1633)
    MapArchitectureObject(ArchitectureObject, BaseMapObject)

**Construction (#1486, verified).** A subject is read through its existing
canonical class and factory -- a database read, ``IndexObject.read`` -- and the
extension is built from that object's typed fields (:meth:`BaseMapObject.mapped`):
the same identity and member objects, no serialization, no class reassignment, no
field shadowing; canonical classes and factories are not modified. ``BaseMapObject``
is a frozen dataclass whose per-object mapping state is its own keyword-only field,
created once per mapped object and never shared between maps.

**Who decides what.** A mapped object owns its expansion and visibility on a map
(:class:`MapObjectState`). The Map stays authoritative for selection, navigation and
graph membership. Live database metadata is authoritative for a database object's
structure -- its inherited fields; the published index is authoritative for its
relationships and analysis, asked through ``IndexedDatabaseObject``'s own governed
methods, which the database extensions use directly with their own identity: one
object combining both, never a contained second subject.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, ClassVar, TypeVar

from rey_lib.db.database_objects import (
    DatabaseColumn, DatabaseFunction, DatabaseObjectListing, DatabaseParameter,
    DatabaseProcedure, DatabaseTable, DatabaseView,
)
from rey_lib.errors.error_utils import DatabaseError
from rey_lib.files.file import File
from rey_lib.inferred_architecture.architecture_objects import (
    ArchitectureArea, ArchitectureObject,
)
from rey_lib.repository_map.index_object import (
    IndexAssignment, IndexClass, IndexContainer, IndexFunction, IndexIdentity, IndexMethod,
    IndexObject, IndexParameter, IndexProperty, IndexReturnSite,
)
from rey_lib.repository_map.indexed_database_object import (
    IndexedDatabaseMember, IndexedDatabaseObject,
)

__all__ = [
    "BaseMapObject", "MapApplication", "MapArchitectureArea", "MapArchitectureObject",
    "MapClass", "MapCodeFunction", "MapCodeParameter", "MapColumn", "MapContainer",
    "MapDatabaseMember",
    "MapFile", "MapFunction", "MapIndexObject", "MapLocalVariable", "MapReturnSite",
    "MapIndexedDatabaseObject", "MapMethod", "MapObjectState", "MapParameter", "MapProcedure",
    "MapProperty",
    "MapTable", "MapViewObject",
]

_Mapped = TypeVar("_Mapped", bound="BaseMapObject")


@dataclass
class MapObjectState:
    """How one mapped object shows on one map: its expansion and the visibility of
    its lines and neighbours. Its own, never shared between maps."""

    #: Its members (columns, parameters, a class's members) are shown.
    expanded: bool = False
    #: Its column-level lines are hidden.
    connections_hidden: bool = False
    #: Its object-to-object relationship lines are hidden.
    relationships_hidden: bool = False
    #: Its immediate neighbours are shown whatever the map's generations.
    neighbours_shown: bool = False
    #: It is shown inside its open container on its own (#1903): a container with any of these
    #: shows only them -- selective expansion -- and one with none shows everything it holds.
    revealed: bool = False


@dataclass(frozen=True)
class BaseMapObject:
    """What every mapped object has as a map object -- never subject behaviour.

    Its mapping state is its own keyword-only field: it never shifts a subject's
    positional fields, is created once per mapped object, and is out of equality
    and hashing.
    """

    map_state: MapObjectState = field(default_factory=MapObjectState, compare=False,
                                      kw_only=True)

    #: The canonical class an extension is built from.
    SUBJECT: ClassVar[type]
    #: A routine: a database object whose members are its parameters.
    IS_ROUTINE: ClassVar[bool] = False
    #: A code-index symbol -- never a database object, executable or not (#1488 J).
    IS_CODE_OBJECT: ClassVar[bool] = False

    def __post_init__(self) -> None:
        """Hold its own copy of the mapping state it was constructed with.

        ``dataclasses.replace`` hands the source object's state back to the
        constructor; holding a copy keeps the two objects' states independent.
        """
        object.__setattr__(self, "map_state", replace(self.map_state))

    def __copy__(self: _Mapped) -> _Mapped:
        """A shallow copy built through its constructor, so it holds its own state."""
        return replace(self)

    @classmethod
    def mapped(cls: type[_Mapped], canonical: Any) -> _Mapped:
        """This extension of one canonical subject, built from its typed fields.

        The subject must be exactly the canonical class -- read through its own
        factory -- so nothing is lost or re-typed on the way: the same identity and
        member objects are carried, never serialized.

        Raises:
            TypeError: When ``canonical`` is not exactly this extension's subject class.
        """
        if type(canonical) is not cls.SUBJECT:
            raise TypeError(f"{cls.__name__} is built from a {cls.SUBJECT.__name__}, "
                            f"not a {type(canonical).__name__}")
        return cls(**{one.name: getattr(canonical, one.name)
                      for one in fields(cls.SUBJECT) if one.init})

    @staticmethod
    def of(canonical: Any) -> "BaseMapObject":
        """The mapped extension of one canonical object: the extension whose subject
        is exactly its class, built by :meth:`mapped`.

        Raises:
            TypeError: When no mapped extension has the object's class as its subject.
        """
        extensions = [one for one in _extensions(BaseMapObject)
                      if one.__dict__.get("SUBJECT") is type(canonical)]
        if len(extensions) != 1:
            raise TypeError(f"no mapped extension has a {type(canonical).__name__} as its subject")
        return extensions[0].mapped(canonical)

    @property
    def is_routine(self) -> bool:
        """Whether it is a routine: its class's fact."""
        return self.IS_ROUTINE

    @property
    def opens(self) -> bool:
        """Whether it opens to show its members on a map."""
        return False

    def toggle_open(self) -> None:
        """Show its members if hidden, hide them if shown."""
        self.map_state.expanded = not self.map_state.expanded

    def toggle_connections(self) -> None:
        """Hide its column-level lines if shown, restore them if hidden."""
        self.map_state.connections_hidden = not self.map_state.connections_hidden

    @property
    def is_open(self) -> bool:
        """Whether its members are shown (#1482 D5)."""
        return self.map_state.expanded

    @property
    def are_column_connections_hidden(self) -> bool:
        """Whether its column-level lines are hidden (#1482 D5)."""
        return self.map_state.connections_hidden

    @property
    def are_relationship_connections_hidden(self) -> bool:
        """Whether its object-to-object relationship lines are hidden (#1482 D5)."""
        return self.map_state.relationships_hidden

    @property
    def are_neighbours_shown(self) -> bool:
        """Whether its immediate neighbours are shown whatever the map's generations (#1482 D5)."""
        return self.map_state.neighbours_shown

    def set_open(self, shown: bool) -> None:
        """Show its members, or hide them (#1482 D5)."""
        self.map_state.expanded = shown

    def set_column_connections_hidden(self, hidden: bool) -> None:
        """Hide its column-level lines, or show them (#1482 D5)."""
        self.map_state.connections_hidden = hidden

    def set_relationship_connections_hidden(self, hidden: bool) -> None:
        """Hide its object-to-object relationship lines, or show them (#1482 D5)."""
        self.map_state.relationships_hidden = hidden

    def set_neighbours_shown(self, shown: bool) -> None:
        """Show its immediate neighbours whatever the map's generations, or not (#1482 D5)."""
        self.map_state.neighbours_shown = shown

    @property
    def canonical_identity(self) -> dict[str, Any]:
        """Its canonical identity, stated by the object itself (#1925, #2149): what it is,
        named by the identity it is held by (``map_identity``) -- never a drawn id. A
        projection only exposes it. Every map object class states its own.

        Raises:
            NotImplementedError: When its class states none.
        """
        raise NotImplementedError(f"{type(self).__name__} states no canonical identity.")

    @property
    def is_revealed(self) -> bool:
        """Whether it is shown inside its open container on its own (#1903)."""
        return self.map_state.revealed

    def set_revealed(self, shown: bool) -> None:
        """Show it inside its open container on its own, or not (#1903)."""
        self.map_state.revealed = shown


def _extensions(base: type) -> list[type]:
    """Every class derived from ``base``, at any depth."""
    found: list[type] = []
    for one in base.__subclasses__():
        found += [one, *_extensions(one)]
    return found


# -- database extensions: live structure, published index knowledge ----------------


def _database_identity(self: Any) -> tuple[str, str, str, str]:
    """Its natural identity as the published index asks it -- schema, name, the
    index's word for its type, and its signature (empty for a table or view) --
    from its inherited canonical identity. What IndexedDatabaseObject's governed
    methods read through ``_identity()``, and its published ``map_identity``: the
    retention key a map holds it by (#1482 D6)."""
    return (self.identity.schema, self.identity.name, self.INDEX_OBJECT_TYPE,
            getattr(self.identity, "signature", "") or "")



def _lineage_identity(self: Any) -> tuple[str, str, str]:
    """(schema, name, the index's word for its type) -- how the lineage reads name the
    object (#1494 C-2); its retention identity, the signature with it, stays opaque."""
    return self.identity.schema, self.identity.name, self.INDEX_OBJECT_TYPE


def _member_identity(self: Any) -> tuple[str, ...]:
    """A held member's one map identity (#1678, #1696): its holder's map identity, then
    its name; the published index's node for it (``db:N``) is a name the map resolves to
    it, never a second identity."""
    return (*self.owner, self.name)


def _database_canonical_identity(self: Any) -> dict[str, Any]:
    """A database object's canonical identity (#2149): its map identity named -- schema,
    name, the index's word for its type, and its signature where it has one."""
    schema, name, object_type, signature = self.map_identity
    return {"kind": "database_object", "schema": schema, "name": name,
            "object_type": object_type, **({"signature": signature} if signature else {})}


def _member_canonical_identity(self: Any) -> dict[str, Any]:
    """A held column's or parameter's canonical identity (#2149): its holder's identity
    and its own name, as its map identity states them (``owner``, then ``name``)."""
    schema, name, object_type, signature = self.owner
    return {"schema": schema, "object": name, "object_type": object_type,
            **({"signature": signature} if signature else {}), self.MEMBER: self.name}


def _index_canonical_identity(identity: IndexIdentity) -> dict[str, Any]:
    """A published code identity, named (#2149): which id it is, and the id."""
    return {"kind": identity.kind, "id": identity.id}


def _owned_canonical_identity(self: Any, key: str) -> dict[str, Any]:
    """A code operation's held part, named (#2149): its kind, its operation's published
    identity, and what distinguishes it there (``key``: its name or its ordinal)."""
    return {"kind": self.KIND,
            "owner": None if self.owner is None else _index_canonical_identity(self.owner),
            key: getattr(self, key)}


def _retain_published(self: Any, published: IndexedDatabaseMember) -> None:
    """Retain the member the index publishes for it (#1698): its published metadata --
    member kind, owner and signature, data type, details -- kept as the index's own
    object, never copied into its fields; the first one a read states is kept."""
    if self.published is None:
        object.__setattr__(self, "published", published)


@dataclass(frozen=True)
class MapColumn(DatabaseColumn, BaseMapObject):
    """A column on a map (#1678): its live catalog column -- every inherited fact and its
    DDL definition unchanged -- and its own map object, held by its table or view; the
    canonical map object of its published index member (#1698), which it retains."""

    SUBJECT: ClassVar[type] = DatabaseColumn
    #: What its name is in its canonical identity (#2149).
    MEMBER: ClassVar[str] = "column"

    #: The map identity of the table or view that holds it.
    owner: tuple[str, ...] = field(default=(), kw_only=True)
    #: Its published index member (#1698); None until a read states it.
    published: IndexedDatabaseMember | None = field(default=None, compare=False, repr=False,
                                                    kw_only=True)

    map_identity = property(_member_identity)
    canonical_identity = property(_member_canonical_identity)
    retain_published = _retain_published


@dataclass(frozen=True)
class MapParameter(DatabaseParameter, BaseMapObject):
    """A routine parameter on a map (#1696): its live parameter -- name, position, type,
    mode and default unchanged, a TABLE parameter a column of the result -- and its own
    map object, held by its procedure or function. An INOUT parameter is one object,
    whichever of its routine's groups shows it. The canonical map object of its published
    index member (#1698), which it retains."""

    SUBJECT: ClassVar[type] = DatabaseParameter
    #: What its name is in its canonical identity (#2149).
    MEMBER: ClassVar[str] = "parameter"

    #: The map identity of the procedure or function that holds it.
    owner: tuple[str, ...] = field(default=(), kw_only=True)
    #: Its published index member (#1698); None until a read states it.
    published: IndexedDatabaseMember | None = field(default=None, compare=False, repr=False,
                                                    kw_only=True)

    map_identity = property(_member_identity)
    canonical_identity = property(_member_canonical_identity)
    retain_published = _retain_published


def _holding_members(cls: type[_Mapped], canonical: Any) -> _Mapped:
    """A database object on a map, built from its canonical object, holding the members
    it declares it contains (``DatabaseObject.MEMBERS``) as their own map objects
    (#1678, #1696): a table's or view's columns as MapColumns, a routine's parameters as
    MapParameters -- each its canonical member still, so the object's lookups, keys, calls
    and DDL read them unchanged. Members no source reported (None) stay None."""
    held = BaseMapObject.mapped.__func__(cls, canonical)
    members = getattr(held, held.MEMBERS)
    if members is None:
        return held
    return replace(held, **{held.MEMBERS: tuple(
        replace(BaseMapObject.of(one), owner=held.map_identity) for one in members)})


@dataclass(frozen=True)
class MapTable(DatabaseTable, BaseMapObject):
    """A table on a map: its live structure, its published index knowledge, its mapping state."""

    SUBJECT: ClassVar[type] = DatabaseTable
    INDEX_OBJECT_TYPE: ClassVar[str] = "table"

    _identity = _database_identity
    is_indexed = IndexedDatabaseObject.is_indexed
    related = IndexedDatabaseObject.related
    reached_by_code = IndexedDatabaseObject.reached_by_code
    map_identity = property(_database_identity)
    canonical_identity = property(_database_canonical_identity)
    lineage_identity = property(_lineage_identity)
    mapped = classmethod(_holding_members)

    @property
    def opens(self) -> bool:
        return self.MEMBERS is not None


@dataclass(frozen=True)
class MapViewObject(DatabaseView, BaseMapObject):
    """A view on a map: its live structure, its published index knowledge, its mapping state."""

    SUBJECT: ClassVar[type] = DatabaseView
    INDEX_OBJECT_TYPE: ClassVar[str] = "view"

    _identity = _database_identity
    is_indexed = IndexedDatabaseObject.is_indexed
    related = IndexedDatabaseObject.related
    reached_by_code = IndexedDatabaseObject.reached_by_code
    map_identity = property(_database_identity)
    canonical_identity = property(_database_canonical_identity)
    lineage_identity = property(_lineage_identity)
    mapped = classmethod(_holding_members)

    @property
    def opens(self) -> bool:
        return self.MEMBERS is not None


def _member_groups(self: Any,
                   returns: tuple[Any, ...] = ()) -> tuple[tuple[str, tuple[Any, ...]], ...]:
    """Its members as a routine panel shows them: Inputs, then Outputs.

    The groups are its parameters' own roles (``DatabaseRoutine.inputs`` /
    ``outputs``) -- an INOUT parameter is in both. ``returns`` are the columns of
    its returned result as the published index states them (return members, #1481):
    after its output parameters under Outputs, never made parameters. A group with
    no members is not shown.
    """
    groups = (("Inputs", tuple(self.inputs)), ("Outputs", (*self.outputs, *returns)))
    return tuple((label, members) for label, members in groups if members)


@dataclass(frozen=True)
class MapProcedure(DatabaseProcedure, BaseMapObject):
    """A procedure on a map: live structure, published index knowledge, its mapping state."""

    SUBJECT: ClassVar[type] = DatabaseProcedure
    INDEX_OBJECT_TYPE: ClassVar[str] = "procedure"
    IS_ROUTINE: ClassVar[bool] = True

    _identity = _database_identity
    is_indexed = IndexedDatabaseObject.is_indexed
    related = IndexedDatabaseObject.related
    reached_by_code = IndexedDatabaseObject.reached_by_code
    map_identity = property(_database_identity)
    canonical_identity = property(_database_canonical_identity)
    lineage_identity = property(_lineage_identity)
    member_groups = _member_groups
    mapped = classmethod(_holding_members)

    @property
    def opens(self) -> bool:
        return self.MEMBERS is not None


@dataclass(frozen=True)
class MapFunction(DatabaseFunction, BaseMapObject):
    """A function on a map: its live structure, its published index knowledge, its mapping state."""

    SUBJECT: ClassVar[type] = DatabaseFunction
    INDEX_OBJECT_TYPE: ClassVar[str] = "function"
    IS_ROUTINE: ClassVar[bool] = True

    _identity = _database_identity
    is_indexed = IndexedDatabaseObject.is_indexed
    related = IndexedDatabaseObject.related
    reached_by_code = IndexedDatabaseObject.reached_by_code
    map_identity = property(_database_identity)
    canonical_identity = property(_database_canonical_identity)
    lineage_identity = property(_lineage_identity)
    member_groups = _member_groups
    mapped = classmethod(_holding_members)

    @property
    def opens(self) -> bool:
        return self.MEMBERS is not None


@dataclass(frozen=True)
class MapIndexedDatabaseObject(IndexedDatabaseObject, BaseMapObject):
    """A database object the published index holds and the live catalog does not show
    (a temporary table, a trigger, an object no live listing holds), with its mapping
    state: its identity and published relationships are the index's, and it is never
    presented as a live database object -- no structure is reconstructed from index rows.

    It is classified by its published ``object_type`` alone: a database object, and a
    routine only where its published type is a routine's.
    """

    SUBJECT: ClassVar[type] = IndexedDatabaseObject
    map_identity = property(IndexedDatabaseObject._identity)
    canonical_identity = property(_database_canonical_identity)
    lineage_identity = property(lambda self: (self.schema, self.name, self.object_type))

    @property
    def opens(self) -> bool:
        """Whether it opens to show its members (#1494): the canonical type its published
        type names contains members -- a table's (a temporary table is one) or a view's
        columns, a routine's parameters, as the index publishes them; a type naming none
        (a trigger), or no canonical type, does not."""
        try:
            return DatabaseObjectListing.object_type(f"{self.object_type}s").MEMBERS is not None
        except DatabaseError:
            return False

    @property
    def is_routine(self) -> bool:
        """Whether its published type is a routine's -- a procedure's or a function's."""
        return self.object_type in (MapProcedure.INDEX_OBJECT_TYPE, MapFunction.INDEX_OBJECT_TYPE)


@dataclass(frozen=True)
class MapDatabaseMember(IndexedDatabaseMember, BaseMapObject):
    """A published database member with no live domain object, on a map (#1698): a
    transform, a Column Zoom variable or statement, a routine's return member, an
    index-only object's column -- its published member as its own map object, held by
    its published node (``db:N``), the one identity the index names it by."""

    SUBJECT: ClassVar[type] = IndexedDatabaseMember
    map_identity = property(lambda self: self.identity)
    #: Its canonical identity (#2149): its published database node, the one identity the
    #: index names it by.
    canonical_identity = property(lambda self: {"kind": "database_member",
                                                "node": self.identity})

    @property
    def published(self) -> IndexedDatabaseMember:
        """Its published member: itself."""
        return self


# -- code extensions over the published index ---------------------------------------


def _code_map_identity(self: Any) -> IndexIdentity:
    """Its published identity: a code symbol's or a class attribute's."""
    return self.identity


@dataclass(frozen=True)
class MapClass(IndexClass, BaseMapObject):
    """A class on a map: its published members -- methods and class attributes -- are its rows."""

    SUBJECT: ClassVar[type] = IndexClass
    IS_CODE_OBJECT: ClassVar[bool] = True
    map_identity = property(_code_map_identity)
    canonical_identity = property(lambda self: _index_canonical_identity(self.identity))

    @property
    def opens(self) -> bool:
        return bool(self.class_members)


@dataclass(frozen=True)
class MapCodeFunction(IndexFunction, BaseMapObject):
    """A function no class owns, on a map as its own object."""

    SUBJECT: ClassVar[type] = IndexFunction
    IS_CODE_OBJECT: ClassVar[bool] = True
    map_identity = property(_code_map_identity)
    canonical_identity = property(lambda self: _index_canonical_identity(self.identity))


@dataclass(frozen=True)
class MapContainer(IndexContainer, BaseMapObject):
    """A structural object of the code index on a map (#1773) -- a repository, a package, a
    module or a symbol: its own map object, named by its node id, whose opened state shows
    its immediate children inside it."""

    SUBJECT: ClassVar[type] = IndexContainer
    map_identity = property(lambda self: ("structure", self.node_id))
    #: Its canonical identity (#2149): its node id, as the structure read states it.
    canonical_identity = property(lambda self: {"kind": "code_structure",
                                                "node_id": self.node_id})


@dataclass(frozen=True)
class MapMethod(IndexMethod, BaseMapObject):
    """A method on a map: its own map object (#1561) -- its published identity and its own
    mapping state -- still owned by its class (its published owner), drawn as a row of
    that class's panel."""

    SUBJECT: ClassVar[type] = IndexMethod
    IS_CODE_OBJECT: ClassVar[bool] = True
    map_identity = property(_code_map_identity)
    canonical_identity = property(lambda self: _index_canonical_identity(self.identity))


@dataclass(frozen=True)
class MapProperty(IndexProperty, BaseMapObject):
    """A property on a map: an owned member of its class, from a published classification."""

    SUBJECT: ClassVar[type] = IndexProperty
    IS_CODE_OBJECT: ClassVar[bool] = True
    map_identity = property(_code_map_identity)
    canonical_identity = property(lambda self: _index_canonical_identity(self.identity))


@dataclass(frozen=True)
class MapCodeParameter(IndexParameter, BaseMapObject):
    """A code operation's declared input on a map (#1700): its published parameter --
    name, place, kind and annotation exactly as written -- held by the operation that
    declares it, a caller's argument landing on it by name."""

    SUBJECT: ClassVar[type] = IndexParameter
    KIND: ClassVar[str] = "parameter"

    #: The map identity of the operation that declares it.
    owner: IndexIdentity | None = field(default=None, kw_only=True)

    map_identity = property(lambda self: (self.owner, self.KIND, self.name))
    canonical_identity = property(lambda self: _owned_canonical_identity(self, "name"))


@dataclass(frozen=True)
class MapReturnSite(IndexReturnSite, BaseMapObject):
    """One published return of a code operation on a map (#1700): what it states it
    returns, held by its operation by its published ordinal."""

    SUBJECT: ClassVar[type] = IndexReturnSite
    KIND: ClassVar[str] = "return_site"

    #: The map identity of the operation it returns from.
    owner: IndexIdentity | None = field(default=None, kw_only=True)

    map_identity = property(lambda self: (self.owner, self.KIND, self.ordinal))
    canonical_identity = property(lambda self: _owned_canonical_identity(self, "ordinal"))


@dataclass(frozen=True)
class MapLocalVariable(BaseMapObject):
    """A local variable a code operation assigns, on a map (#1700): the one map object
    an assigned-local row stands for, identified by its operation and its name. It holds
    every published assignment site of it (IndexAssignment, code.assignment_vw), in
    published order, each with its own evidence -- the grouping of its operation's
    assignments by target is its own, never the presentation's. No published domain
    class is the variable itself."""

    KIND: ClassVar[str] = "local_variable"

    #: The map identity of the operation that assigns it, and its name as assigned.
    owner: IndexIdentity
    name: str
    #: Its published assignment sites.
    assignments: tuple[IndexAssignment, ...] = ()

    map_identity = property(lambda self: (self.owner, self.KIND, self.name))
    canonical_identity = property(lambda self: _owned_canonical_identity(self, "name"))

    @classmethod
    def assigned_in(cls, owner: IndexIdentity,
                    assignments: tuple[IndexAssignment, ...]) -> tuple["MapLocalVariable", ...]:
        """The local variables ``assignments`` assign in the operation ``owner`` names --
        one per target, in the order each is first assigned, each holding all its sites."""
        sites: dict[str, list[IndexAssignment]] = {}
        for one in assignments:
            sites.setdefault(one.target_chain, []).append(one)
        return tuple(cls(owner=owner, name=name, assignments=tuple(found))
                     for name, found in sites.items())


@dataclass(frozen=True)
class MapApplication(BaseMapObject):
    """An application on the Flow Charts overview (#1703): the one map object an
    application node stands for, identified by the published repository key its entry
    flows state (the flows read's entry_repository_key) and holding those flows' keys --
    the grouping the overview draws. No domain application class: an exception to rule
    144 item 3 the user authorized (2026-11-26)."""

    KIND: ClassVar[str] = "flow_application"

    #: The published repository key: its identity and the name it is drawn by.
    repository_key: str
    #: The keys of its entry flows, in published order.
    flow_keys: tuple[str, ...] = ()

    map_identity = property(lambda self: (self.KIND, self.repository_key))
    canonical_identity = property(lambda self: {"kind": self.KIND,
                                                "repository_key": self.repository_key})

    @classmethod
    def of_flows(cls, flows: list[dict[str, Any]]) -> tuple["MapApplication", ...]:
        """The applications the flows read's rows state: one per entry repository key, in
        key order, each holding its flows' keys."""
        grouped: dict[str, list[str]] = {}
        for flow in flows:
            grouped.setdefault(str(flow["entry_repository_key"]), []).append(str(flow["flow_key"]))
        return tuple(cls(repository_key=key, flow_keys=tuple(keys))
                     for key, keys in sorted(grouped.items()))


@dataclass(frozen=True)
class MapIndexObject(IndexObject, BaseMapObject):
    """A published symbol with no specialized mapped extension -- a module variable, a
    re-export -- as the canonical IndexObject states it: its published identity,
    members, relationships and provenance, nothing inferred."""

    SUBJECT: ClassVar[type] = IndexObject
    IS_CODE_OBJECT: ClassVar[bool] = True
    map_identity = property(_code_map_identity)
    canonical_identity = property(lambda self: _index_canonical_identity(self.identity))


# -- inferred-architecture extensions (#1633) ---------------------------------------


def _architecture_map_identity(self: Any) -> tuple[str, int]:
    """Its published canonical identity: an area's or a logical object's."""
    return self.identity


@dataclass(frozen=True)
class MapArchitectureArea(ArchitectureArea, BaseMapObject):
    """An architecture area on a map: a feature panel, opened to show the logical
    objects placed in it."""

    SUBJECT: ClassVar[type] = ArchitectureArea
    map_identity = property(_architecture_map_identity)
    canonical_identity = property(lambda self: {"kind": self.KIND, "area_id": self.area_id})

    @property
    def opens(self) -> bool:
        return not self.is_empty


@dataclass(frozen=True)
class MapArchitectureObject(ArchitectureObject, BaseMapObject):
    """A logical object on a map: drawn inside the area it is placed in."""

    SUBJECT: ClassVar[type] = ArchitectureObject
    map_identity = property(_architecture_map_identity)
    canonical_identity = property(lambda self: {"kind": self.KIND, "object_id": self.object_id})


# -- the mapped file --------------------------------------------------------------


class MapFile(File):
    """A file on a map (#1493): the canonical File of an indexed source file, a File
    subclass as its formats are -- built by File's own construction, never through
    BaseMapObject.mapped, and registered as no format, so File.for_path never answers one.

    It is named by its configured identity -- beneath the root the index's repositories
    are configured under, ``<repository>/<path>`` as the index states it -- and never
    resolved or authorized here: its host does that when it is opened.
    """

    #: The identity kind its host opens a configured file by.
    KIND: ClassVar[str] = "configured_file"
    #: The configured root the index's repositories sit beneath.
    ROOT: ClassVar[str] = "{apps}"

    def __init__(self, relative_path: str) -> None:
        """The file at ``relative_path`` beneath ``ROOT``: its configured location, never
        a resolved physical path."""
        super().__init__(Path(self.ROOT) / relative_path)
        #: Where it is beneath ``ROOT``, as the index states it.
        self.relative_path = relative_path

    @property
    def map_identity(self) -> tuple[str, str]:
        """How a map holds it: its configured identity."""
        return self.ROOT, self.relative_path

    @property
    def canonical_identity(self) -> dict[str, Any]:
        """Its canonical identity (#2149): its configured identity, as its host opens it."""
        return {"kind": self.KIND, "root": self.ROOT, "relative_path": self.relative_path}

    def opening(self, line: int | None = None) -> dict[str, Any]:
        """Its opening through its host: its configured identity, and the line it is to
        show -- its own focus -- where one is given."""
        shown = int(line) if line and int(line) > 0 else None
        if shown is not None:
            self.focus(line=shown)
        return {"identity": {"kind": self.KIND, "root": self.ROOT,
                             "relative_path": self.relative_path},
                **({"focus": {"line": shown}} if shown is not None else {})}
