"""The relationships of one Map (#1491, #1482 D3): each the meaning of one relationship
the governed reads state, never how it is drawn.

    MapRelationship                 the common contract: identity, ends, kind, details
      IndexReference                (a) a relationship the index's traversal read states
      ForeignKey                    (b) a foreign key the schema read states
      ForeignKeyColumn              (c) one column pair of such a foreign key
      Derivation                    (d) one derivation step the lineage reads state
      ArchitectureRelationship      (e) a relationship between two logical objects (#1699)
      AreaLink                      (f) a link between two architecture areas (#1699)
      ArgumentPass                  (g) an argument passing a value into a call (#1700)

**Identity.** Deterministic and canonical: the index's own id for what the index
states, the foreign key's own identity and its columns' for a key, the published ids
of the objects or areas an architecture relationship joins -- never a drawn node id.
The Map retains each by it (#1491 Q4): met again, it is the same object.

**Ends.** The canonical identities of what it joins: the index's node ids for what
the index states; (schema, table) and (schema, table, column) for a key; a logical
object's or an area's own canonical identity for an architecture relationship.

**Not here.** How a relationship is drawn -- its pill, its halves, its marks, its
rows and its drawn id -- is the presentation's (#1493); a column flow is a drawn
summary of derivations, never a relationship (#1491 Q2).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from rey_lib.db.postgres_references import CREATE_OPERATIONS, WRITE_OPERATIONS
from rey_lib.inferred_architecture.architecture_objects import (
    ArchitectureArea, ArchitectureObject,
)

if TYPE_CHECKING:
    from rey_lib.db.database_objects import DatabaseForeignKey
    from rey_lib.repository_map.index_object import IndexArgument

__all__ = ["AreaLink", "ArchitectureRelationship", "ArgumentPass", "Derivation", "ForeignKey",
           "ForeignKeyColumn", "IndexReference", "MapRelationship", "StructureDependency"]


@dataclass(frozen=True)
class MapRelationship:
    """What every relationship on a map is: its identity, its two ends, its kind and
    its details -- facts, never display rows."""

    #: Its kind of relationship, the first part of its identity.
    KIND: ClassVar[str]

    @property
    def identity(self) -> tuple[Any, ...]:
        """Its canonical identity: its kind, then what distinguishes it within it."""
        raise NotImplementedError

    @property
    def canonical_identity(self) -> dict[str, Any]:
        """Its canonical identity, stated by the relationship itself (#1925, #2150): its
        kind, what distinguishes it, and its ends where it holds them -- named as the end
        objects name themselves. A line or a relationship pill only exposes it."""
        raise NotImplementedError

    @property
    def source(self) -> Any:
        """The canonical identity of the end it starts at."""
        raise NotImplementedError

    @property
    def target(self) -> Any:
        """The canonical identity of the end it reaches."""
        raise NotImplementedError

    def details(self) -> dict[str, Any]:
        """What it states about itself, as facts."""
        raise NotImplementedError


@dataclass(frozen=True)
class IndexReference(MapRelationship):
    """(a) One relationship the index's bounded traversal read states
    (``code.f_object_map_table_context``, #1489 ruling A): its kind, the published
    operations it performs and the statements responsible for them."""

    KIND: ClassVar[str] = "index_reference"

    #: The read's own id for it.
    reference_id: str
    #: The index's node ids of its ends, as the read states them.
    from_node: str
    to_node: str
    #: Its relationship kind, as published.
    kind: str
    #: The published operations it performs, in the read's order.
    operations: tuple[str, ...] = ()
    #: The statements responsible for it, as published.
    statements: tuple[dict[str, Any], ...] = ()
    #: Its evidence, as published (#1489 ruling A).
    evidence: tuple[dict[str, Any], ...] = ()

    @classmethod
    def read(cls, edge: dict[str, Any]) -> "IndexReference":
        """The relationship one traversal-read edge states, by its own ids."""
        return cls(reference_id=str(edge["id"]), from_node=str(edge["source"]),
                   to_node=str(edge["target"]), kind=str(edge["kind"]),
                   operations=tuple(str(one) for one in edge.get("operations") or ()),
                   statements=tuple(dict(one) for one in edge.get("statements") or ()),
                   evidence=tuple(dict(one) for one in edge.get("evidence") or ()))

    @property
    def identity(self) -> tuple[Any, ...]:
        return self.KIND, self.reference_id

    @property
    def canonical_identity(self) -> dict[str, Any]:
        return {"kind": self.KIND, "reference_id": self.reference_id,
                "relationship": self.kind, "source": {"node": self.from_node},
                "target": {"node": self.to_node}}

    @property
    def source(self) -> str:
        return self.from_node

    @property
    def target(self) -> str:
        return self.to_node

    @property
    def changes_data(self) -> bool:
        """Whether one of its published operations changes data: creates its target or
        writes to it (#1477). A call, a read or a reference does not."""
        return bool(set(self.operations) & (set(WRITE_OPERATIONS) | set(CREATE_OPERATIONS)))

    def details(self) -> dict[str, Any]:
        return {"kind": self.kind, "source": self.source, "target": self.target,
                "operations": list(self.operations),
                "statements": [dict(one) for one in self.statements],
                "evidence": [dict(one) for one in self.evidence]}


@dataclass(frozen=True)
class ForeignKey(MapRelationship):
    """(b) One foreign key the schema read states, between its table and the table it
    references: the canonical ``DatabaseForeignKey`` itself, never a copy of it."""

    KIND: ClassVar[str] = "foreign_key"

    key: DatabaseForeignKey

    @property
    def identity(self) -> tuple[Any, ...]:
        return self.KIND, self.key.table.schema, self.key.table.name, self.key.name

    @property
    def canonical_identity(self) -> dict[str, Any]:
        return {"kind": self.KIND, "constraint": self.key.name,
                "source": {"kind": "database_object", "schema": self.key.table.schema,
                           "name": self.key.table.name},
                "target": {"kind": "database_object", "schema": self.key.referenced_schema,
                           "name": self.key.referenced_table}}

    @property
    def source(self) -> tuple[str, str]:
        return self.key.table.schema, self.key.table.name

    @property
    def target(self) -> tuple[str, str]:
        return self.key.referenced_schema, self.key.referenced_table

    def details(self) -> dict[str, Any]:
        return {"constraint": self.key.name, "columns": list(self.key.columns),
                "referenced_columns": list(self.key.referenced_columns)}


@dataclass(frozen=True)
class ForeignKeyColumn(MapRelationship):
    """(c) One column pair of a foreign key: its column and the column it references
    (#1491 Q3) -- identified by the key's identity and the two columns', never a
    drawn id; a key never pairs the same two columns twice."""

    KIND: ClassVar[str] = "foreign_key_column"

    key: DatabaseForeignKey
    column: str
    referenced_column: str

    @classmethod
    def pairs(cls, key: DatabaseForeignKey) -> tuple["ForeignKeyColumn", ...]:
        """Each column pair of ``key``, in its order."""
        return tuple(cls(key, column, referenced)
                     for column, referenced in zip(key.columns, key.referenced_columns))

    @property
    def identity(self) -> tuple[Any, ...]:
        return (self.KIND, self.key.table.schema, self.key.table.name, self.key.name,
                self.column, self.referenced_column)

    @property
    def canonical_identity(self) -> dict[str, Any]:
        return {"kind": self.KIND, "constraint": self.key.name,
                "source": {"schema": self.key.table.schema, "object": self.key.table.name,
                           "column": self.column},
                "target": {"schema": self.key.referenced_schema,
                           "object": self.key.referenced_table,
                           "column": self.referenced_column}}

    @property
    def source(self) -> tuple[str, str, str]:
        return self.key.table.schema, self.key.table.name, self.column

    @property
    def target(self) -> tuple[str, str, str]:
        return self.key.referenced_schema, self.key.referenced_table, self.referenced_column

    def details(self) -> dict[str, Any]:
        return {"constraint": self.key.name, "columns": [self.column],
                "referenced_columns": [self.referenced_column]}


@dataclass(frozen=True)
class Derivation(MapRelationship):
    """(d) One derivation step the lineage reads state (``code.f_object_map_column_lineage``,
    ``_column_focus``): from one indexed member to the next, with its evidence."""

    KIND: ClassVar[str] = "derivation"

    #: The index's own id for the step.
    reference_id: str
    #: The index's node ids of the members it joins.
    from_node: str
    to_node: str
    #: Its reference kind, as published (an input to a transform, an output of one).
    reference_kind: str
    #: Its evidence, as published.
    evidence: tuple[dict[str, Any], ...] = ()

    @classmethod
    def read(cls, edge: dict[str, Any]) -> "Derivation":
        """The derivation one lineage-read edge states, by its own ids."""
        return cls(reference_id=str(edge["id"]), from_node=str(edge["source"]),
                   to_node=str(edge["target"]), reference_kind=str(edge["kind"]),
                   evidence=tuple(dict(one) for one in edge.get("evidence") or ()))

    @property
    def identity(self) -> tuple[Any, ...]:
        return self.KIND, self.reference_id

    @property
    def canonical_identity(self) -> dict[str, Any]:
        return {"kind": self.KIND, "reference_id": self.reference_id,
                "reference_kind": self.reference_kind, "source": {"node": self.from_node},
                "target": {"node": self.to_node}}

    @property
    def source(self) -> str:
        return self.from_node

    @property
    def target(self) -> str:
        return self.to_node

    def details(self) -> dict[str, Any]:
        return {"reference_kind": self.reference_kind, "source": self.source,
                "target": self.target, "evidence": [dict(one) for one in self.evidence]}


@dataclass(frozen=True)
class ArchitectureRelationship(MapRelationship):
    """(e) One published relationship between two logical objects
    (``code.f_object_map_relationships``, #1699): the objects it links, in its direction,
    whether it is direct, and the entries that establish it."""

    KIND: ClassVar[str] = "architecture_relationship"

    #: The canonical objects it links, from one to the other, and their keys.
    object_id: int
    linked_object_id: int
    object_key: str = ""
    linked_object_key: str = ""
    #: Whether it is direct, as published.
    is_direct: bool = False
    #: The entries that establish it, as published.
    entry_count: int | None = None
    entry_code_symbol_ids: tuple[int, ...] = ()

    @classmethod
    def read(cls, row: dict[str, Any]) -> "ArchitectureRelationship":
        """The relationship one relationships-read row publishes, by its own ids."""
        count = row.get("entry_count")
        return cls(object_id=int(row["canonical_object_id"]),
                   linked_object_id=int(row["linked_canonical_object_id"]),
                   object_key=str(row.get("object_key") or ""),
                   linked_object_key=str(row.get("linked_object_key") or ""),
                   is_direct=bool(row.get("is_direct")),
                   entry_count=None if count is None else int(count),
                   entry_code_symbol_ids=tuple(int(one) for one in
                                               row.get("entry_code_symbol_ids") or ()))

    @property
    def identity(self) -> tuple[Any, ...]:
        return self.KIND, self.object_id, self.linked_object_id

    @property
    def canonical_identity(self) -> dict[str, Any]:
        return {"kind": self.KIND,
                "source": {"kind": ArchitectureObject.KIND, "object_id": self.object_id},
                "target": {"kind": ArchitectureObject.KIND, "object_id": self.linked_object_id}}

    @property
    def source(self) -> tuple[str, int]:
        return ArchitectureObject.KIND, self.object_id

    @property
    def target(self) -> tuple[str, int]:
        return ArchitectureObject.KIND, self.linked_object_id

    def details(self) -> dict[str, Any]:
        return {"object_key": self.object_key, "linked_object_key": self.linked_object_key,
                "is_direct": self.is_direct, "entry_count": self.entry_count,
                "entry_code_symbol_ids": list(self.entry_code_symbol_ids)}


@dataclass(frozen=True)
class ArgumentPass(MapRelationship):
    """(g) One published argument passing a value into a resolved call (#1700): the call's
    own relationship and its argument exactly as written (IndexArgument), from the input
    or local variable that is the value's one source to the callee's parameter its
    keyword names, else to the callee. A line drawing several passes is the drawing's,
    never a relationship."""

    KIND: ClassVar[str] = "argument_pass"

    #: The published relationship of the call it is an argument of.
    code_relationship_id: int
    #: The argument, as published.
    argument: IndexArgument
    #: The canonical identities of its ends: the source the map holds for the value, and
    #: the parameter it lands on or the callee.
    from_end: Any
    to_end: Any

    @property
    def identity(self) -> tuple[Any, ...]:
        return self.KIND, self.code_relationship_id, self.argument.ordinal

    @property
    def canonical_identity(self) -> dict[str, Any]:
        # Its published call relationship and the argument's place in it identify it.
        return {"kind": self.KIND, "code_relationship_id": self.code_relationship_id,
                "ordinal": self.argument.ordinal}

    @property
    def source(self) -> Any:
        return self.from_end

    @property
    def target(self) -> Any:
        return self.to_end

    def details(self) -> dict[str, Any]:
        return {"code_relationship_id": self.code_relationship_id,
                "ordinal": self.argument.ordinal, "keyword": self.argument.keyword,
                "argument_form": self.argument.argument_form,
                "argument_kind": self.argument.argument_kind,
                "expression": self.argument.expression}


@dataclass(frozen=True)
class AreaLink(MapRelationship):
    """(f) One published link between two architecture areas
    (``code.f_object_map_area_links``, #1699): the areas it joins, in its direction, and
    how many relationships -- and how many direct ones -- cross it."""

    KIND: ClassVar[str] = "area_link"

    #: The areas it joins, from one to the other, and their labels.
    from_area_id: int
    to_area_id: int
    from_area_label: str = ""
    to_area_label: str = ""
    #: The relationships that cross it, and the direct ones among them, as published.
    relationship_count: int = 0
    direct_relationship_count: int = 0

    @classmethod
    def read(cls, row: dict[str, Any]) -> "AreaLink":
        """The link one area-links-read row publishes, by its own ids."""
        return cls(from_area_id=int(row["from_area_id"]), to_area_id=int(row["to_area_id"]),
                   from_area_label=str(row.get("from_area_label") or ""),
                   to_area_label=str(row.get("to_area_label") or ""),
                   relationship_count=int(row["relationship_count"]),
                   direct_relationship_count=int(row["direct_relationship_count"]))

    @property
    def identity(self) -> tuple[Any, ...]:
        return self.KIND, self.from_area_id, self.to_area_id

    @property
    def canonical_identity(self) -> dict[str, Any]:
        return {"kind": self.KIND,
                "source": {"kind": ArchitectureArea.KIND, "area_id": self.from_area_id},
                "target": {"kind": ArchitectureArea.KIND, "area_id": self.to_area_id}}

    @property
    def source(self) -> tuple[str, int]:
        return ArchitectureArea.KIND, self.from_area_id

    @property
    def target(self) -> tuple[str, int]:
        return ArchitectureArea.KIND, self.to_area_id

    def details(self) -> dict[str, Any]:
        return {"from_area_label": self.from_area_label, "to_area_label": self.to_area_label,
                "relationship_count": self.relationship_count,
                "direct_relationship_count": self.direct_relationship_count}


@dataclass(frozen=True)
class StructureDependency(MapRelationship):
    """(g) The resolved relationships of one kind between two drawn structural objects of the
    code index (``code.f_object_map_structure_links``, #1773): each relationship's ends
    attributed to the most specific object drawn there, so a collapsed container stands for
    everything beneath it and nothing is counted at two levels."""

    KIND: ClassVar[str] = "structure_dependency"

    #: The drawn objects it joins, from one to the other, by their node ids.
    source_node_id: str
    target_node_id: str
    #: The kind of the relationships it counts (call, import, inherits ...), and how many.
    edge_kind: str
    relationship_count: int = 0

    @classmethod
    def read(cls, row: dict[str, Any]) -> "StructureDependency":
        """The dependency one structure-links row publishes."""
        return cls(source_node_id=str(row["source_node_id"]),
                   target_node_id=str(row["target_node_id"]), edge_kind=str(row["edge_kind"]),
                   relationship_count=int(row["relationship_count"]))

    @property
    def identity(self) -> tuple[Any, ...]:
        return self.KIND, self.source_node_id, self.target_node_id, self.edge_kind

    @property
    def canonical_identity(self) -> dict[str, Any]:
        return {"kind": self.KIND, "edge_kind": self.edge_kind,
                "source": {"kind": "code_structure", "node_id": self.source_node_id},
                "target": {"kind": "code_structure", "node_id": self.target_node_id}}

    @property
    def source(self) -> tuple[str, str]:
        return "structure", self.source_node_id

    @property
    def target(self) -> tuple[str, str]:
        return "structure", self.target_node_id

    def details(self) -> dict[str, Any]:
        return {"edge_kind": self.edge_kind, "relationship_count": self.relationship_count}
