"""The inferred architecture's canonical objects (#1633, #1635): an area and a logical object.

The published inferred architecture (rule architecture_lives_in_the_database) read as
domain objects, as the database domain's DatabaseTable and the code index's IndexClass
are: each owns its identity and the published facts that are its own, and nothing else.

    ArchitectureArea    one area of the current generation: its key, label, purpose
                        statement, sort order, published counts and the logical objects placed in it
                        (its membership -- the area's fact, never repeated on an object)
    ArchitectureObject  one logical object (a canonical object claim): its key,
                        responsibility, evaluation and the physical implementation it
                        is published as owned by (its physical identity -- the
                        object's fact, never repeated on an area)

Both are built from their governed reads' rows (code.f_object_map_areas,
code.f_object_map_placements, code.f_object_map_claims) and never from a drawn node.
Their map extensions are MapArchitectureArea and MapArchitectureObject
(map_objects.py); the relationships between objects stay the published index's.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Iterable, Mapping

from rey_lib.errors.error_utils import AppError

__all__ = ["ArchitectureArea", "ArchitectureObject"]


@dataclass(frozen=True)
class ArchitectureArea:
    """One published architecture area: a major feature of the estate."""

    #: Its published identity within the generation it belongs to.
    area_id: int
    #: Its published key, label and purpose statement.
    area_key: str
    label: str
    statement: str
    #: Where it stands among the areas, as published.
    sort_order: int
    #: Its published counts (#1702): the logical objects claimed in it, and the
    #: relationships within it and crossing its boundary.
    claim_count: int
    internal_relationship_count: int
    crossing_relationship_count: int
    #: The logical objects placed in it (canonical object ids), in id order.
    members: tuple[int, ...] = ()

    #: The identity kind an area is held by.
    KIND: ClassVar[str] = "inferred_architecture_area"

    @property
    def identity(self) -> tuple[str, int]:
        """Its canonical identity: one area of the published architecture."""
        return self.KIND, self.area_id

    def subject_reference(self) -> dict[str, Any]:
        """This area as a subject (#1955, #2149): its durable area key -- never its
        generation-scoped id."""
        return {"kind": self.KIND, "area_key": self.area_key}

    @property
    def is_empty(self) -> bool:
        """Whether no indexed logical object is placed in it."""
        return not self.members

    @classmethod
    def from_rows(cls, row: Mapping[str, Any],
                  placements: Iterable[Mapping[str, Any]]) -> "ArchitectureArea":
        """The area one ``code.f_object_map_areas`` row publishes, with its placements.

        Raises:
            AppError: When the row lacks a published fact the area owns.
        """
        try:
            area_id = int(row["inferred_architecture_area_id"])
            return cls(area_id=area_id, area_key=str(row["area_key"]),
                       label=str(row["area_label"]), statement=str(row["statement"]),
                       sort_order=int(row["sort_order"]),
                       claim_count=int(row["claim_count"]),
                       internal_relationship_count=int(row["internal_relationship_count"]),
                       crossing_relationship_count=int(row["crossing_relationship_count"]),
                       members=tuple(sorted({int(p["canonical_object_id"]) for p in placements
                                             if int(p["inferred_architecture_area_id"]) == area_id})))
        except KeyError as missing:
            raise AppError(f"The area read publishes no {missing}.") from missing


@dataclass(frozen=True)
class ArchitectureObject:
    """One published logical object: a responsibility and the code that owns it."""

    #: Its published identity (the canonical object claim's id) and key.
    object_id: int
    object_key: str
    responsibility: str
    #: Its published evaluation against the index, and why.
    evaluation_outcome: str
    evaluation_reason: str
    #: The physical implementation it is published as owned by: the code symbol, its
    #: qualified name and kind, and the indexed source file it is defined in.
    owner_code_symbol_id: int | None
    owner_qualified_name: str
    owner_kind: str
    owner_subject_id: str
    #: Its published seam and boundary, and the index's counts about it.
    public_seam: str
    must_not_bypass: str
    consumer_files: int | None
    dependencies: int | None
    unresolved_edges: int | None

    #: The identity kind a logical object is held by.
    KIND: ClassVar[str] = "canonical_object"

    @property
    def identity(self) -> tuple[str, int]:
        """Its canonical identity: one published canonical object."""
        return self.KIND, self.object_id

    def subject_reference(self) -> dict[str, Any]:
        """This logical object as a subject (#1955, #2149): its durable object key -- never
        its publication-scoped claim id."""
        return {"kind": self.KIND, "object_key": self.object_key}

    @property
    def label(self) -> str:
        """What it reads as: its owner's qualified name, else its key."""
        return self.owner_qualified_name or self.object_key

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "ArchitectureObject":
        """The logical object one ``code.f_object_map_claims`` row publishes.

        Its identity is required; every other fact is the row's as published, absent
        where the row states none -- as the object map has always read a claim.

        Raises:
            AppError: When the row publishes no canonical object id.
        """
        def text(name: str) -> str:
            return str(row.get(name) or "")

        def count(name: str) -> int | None:
            return None if row.get(name) is None else int(row[name])

        try:
            symbol = row.get("owner_code_symbol_id")
            return cls(object_id=int(row["canonical_object_id"]), object_key=text("object_key"),
                       responsibility=text("responsibility"),
                       evaluation_outcome=text("evaluation_outcome") or "unevaluated",
                       evaluation_reason=text("evaluation_reason"),
                       owner_code_symbol_id=None if symbol is None else int(symbol),
                       owner_qualified_name=text("owner_qualified_name"),
                       owner_kind=text("owner_kind"), owner_subject_id=text("owner_subject_id"),
                       public_seam=text("public_seam"), must_not_bypass=text("must_not_bypass"),
                       consumer_files=count("consumer_files"), dependencies=count("dependencies"),
                       unresolved_edges=count("unresolved_edges"))
        except KeyError as missing:
            raise AppError(f"The object read publishes no {missing}.") from missing
