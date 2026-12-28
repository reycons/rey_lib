"""A database object as the code index knows it (backlog 696).

The code index is knowledge Rey publishes ABOUT database objects -- whether an
object was indexed, which objects it relates to, and which code reaches it
through a procedure-map binding. It is not the database object's own state:
``DatabaseTable``, ``DatabaseView`` and the rest say what the database says,
and none of them depends on this. A caller that wants both combines them.

``IndexedDatabaseObject`` is the one owner of these reads; there is no general
way to query the code index through it. Every read is asked by the object's
natural identity -- schema, name, type and signature -- so two overloads of a
routine are never answered as one.

The reads are governed functions (#541) -- code.f_indexed_object_exists,
f_indexed_object_related, f_indexed_object_reached_by_code -- bound in the
control procedure map and asked through the ``Control`` the caller hands over,
as every governed read is: no statement is written here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = ["IndexedCodeReach", "IndexedDatabaseMember", "IndexedDatabaseObject",
           "IndexedRelation"]


@dataclass(frozen=True)
class IndexedRelation:
    """One object related to an indexed object, and how, as the index states it."""

    schema: str
    name: str
    object_type: str
    signature: str
    definition: str
    reference_kind: str


@dataclass(frozen=True)
class IndexedCodeReach:
    """One piece of code reaching an indexed object through a procedure-map binding."""

    installation: str
    map_name: str
    repository_key: str
    relative_path: str
    qualified_name: str
    binding_name: str


@dataclass(frozen=True)
class IndexedDatabaseObject:
    """A database object as the code index knows it, by its natural identity.

    ``object_type`` is the index's own word for the kind -- ``table``, ``view``,
    ``procedure``, ``function`` -- and ``signature`` is part of the identity:
    empty for an object that has none, never ignored for one that does.
    """

    schema: str
    name: str
    object_type: str
    signature: str = ""

    @property
    def label(self) -> str:
        """Its qualified display name, independent of its overload signature."""
        return f"{self.schema}.{self.name}"

    def member(self, node: str, member_kind: str, name: str, *, data_type: str = "",
               ordinal: int | None = None, mode: str = "",
               expression: str = "", language: str = "") -> IndexedDatabaseMember:
        """One of its members as the index publishes it (#1491 Q6), owned by it."""
        return IndexedDatabaseMember(owner=self, node=node, member_kind=member_kind,
                                     name=name, data_type=data_type, ordinal=ordinal,
                                     mode=mode, expression=expression, language=language)

    def is_indexed(self, control: Any) -> bool:
        """Whether the index has ever seen this object.

        Not the same answer as "nothing relates to it": an object absent from
        the index says nobody looked, and a caller must be able to tell.
        """
        return control.indexed_object_exists(*self._identity())

    def related(self, control: Any, *, reverse: bool) -> tuple[IndexedRelation, ...]:
        """One direction of this object's edges, as the index states them.

        ``reverse`` False: what this object depends on. True: what depends on
        it. An object the index has never seen relates to nothing here --
        ``is_indexed`` is what tells that apart from having no relations.
        """
        return tuple(
            IndexedRelation(
                schema=_text(row, "schema_name"),
                name=_text(row, "object_name"),
                object_type=_text(row, "object_type"),
                signature=_text(row, "signature"),
                definition=_text(row, "definition"),
                reference_kind=_text(row, "reference_kind"),
            )
            for row in control.indexed_object_related(*self._identity(), reverse)
        )

    def reached_by_code(self, control: Any) -> tuple[IndexedCodeReach, ...]:
        """Code that reaches this object through a procedure-map binding, one hop."""
        return tuple(
            IndexedCodeReach(
                installation=_text(row, "installation"),
                map_name=_text(row, "map_name"),
                repository_key=_text(row, "repository_key"),
                relative_path=_text(row, "relative_path"),
                qualified_name=_text(row, "qualified_name"),
                binding_name=_text(row, "binding_name"),
            )
            for row in control.indexed_object_reached_by_code(*self._identity())
        )

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> IndexedDatabaseObject:
        """The object one row of an index read names, by its natural identity (#3200)."""
        return cls(schema=_text(row, "schema_name"), name=_text(row, "object_name"),
                   object_type=_text(row, "object_type"), signature=_text(row, "signature"))

    @classmethod
    def matches(cls, control: Any, reference: dict[str, Any]) -> list[dict[str, Any]]:
        """The published rows one object reference names (#3200): more than one where two
        indexed sources hold the object and the reference names no source."""
        rows = control.index_database_objects(f"{reference['schema']}.{reference['name']}")
        return [row for row in rows
                if _text(row, "object_type") == reference["object_type"]
                and _text(row, "signature") == reference.get("signature", "")
                and reference.get("source") in (None, _text(row, "source_key"))]

    def member_of(self, row: dict[str, Any]) -> IndexedDatabaseMember:
        """The member one row of code.f_index_database_members states."""
        return self.member(
            f"db:{row.get('db_node_id')}", _text(row, "member_kind"), _text(row, "member_name"),
            data_type=_text(row, "data_type"), ordinal=row.get("ordinal"),
            mode=_text(row, "member_mode"), expression=_text(row, "expression"),
            language=_text(row, "language"))

    def section_items(self, control: Any, row: dict[str, Any],
                      section: str) -> tuple[str, list[dict[str, Any]]]:
        """One section of this object (#3197): its knowledge and items, read only for it."""
        if section == "behaviour":
            definition = row.get("definition")
            if not definition:
                return "unknown", []
            return "present", [{"kind": "definition", "text": definition}]
        if section not in ("signature", "members"):
            return "unknown", []
        rows = control.index_database_members(row["code_db_object_id"])
        if section == "signature":
            declared = [one for one in rows
                        if one["member_kind"] in ("column", "parameter", "return")]
            head = {"kind": "declaration", "object_type": self.object_type,
                    "signature": self.signature, "return_type_kind": row.get("return_type_kind"),
                    "returns_set": row.get("returns_set")}
            return "present", [head, *[self.member_facts(one) for one in declared]]
        items = [self.member_facts(one) for one in rows]
        return ("present" if items else "absent"), items

    def member_facts(self, row: dict[str, Any]) -> dict[str, Any]:
        """One member with the reference that names it and its published facts."""
        member = self.member_of(row)
        item = {"object": member.subject_reference(), "kind": member.member_kind,
                "ordinal": member.ordinal, "data_type": member.data_type,
                "line": row.get("source_line")}
        for key, value in (("mode", member.mode), ("expression", member.expression),
                           ("language", member.language),
                           ("has_default", row.get("has_default"))):
            if value:
                item[key] = value
        return item

    def reference_item(self, row: dict[str, Any], incoming: bool,
                       near: dict[str, Any]) -> dict[str, Any]:
        """One row of code.f_index_database_references: both ends -- ``near`` is this
        object's, or its member's -- and whether it is inside this object."""
        other = IndexedDatabaseObject.from_row(row)
        end = other.subject_reference()
        if row.get("member_name"):
            end = other.member_of(row).subject_reference()
        item = {"kind": row["reference_kind"], "from": end if incoming else near,
                "to": near if incoming else end,
                "count": int(row.get("occurrence_count") or 0)}
        if row.get("operations"):
            item["operations"] = list(row["operations"])
        if other == self:
            item["internal"] = True
        return item

    def _identity(self) -> tuple[str, str, str, str]:
        """Its whole natural identity, as every read is asked by it: the signature too."""
        return self.schema, self.name, self.object_type, self.signature or ""

    def subject_reference(self) -> dict[str, Any]:
        """This object as a subject (#1955, #2149): its published index identity -- the
        index states no live connection or catalog for it, and none is invented."""
        return {"kind": "indexed_database_object", "schema": self.schema, "name": self.name,
                "object_type": self.object_type, "signature": self.signature or ""}


@dataclass(frozen=True)
class IndexedDatabaseMember:
    """One member of an indexed database object as the index publishes it (#1491 Q6):
    a column, a parameter, a function's return member, a transform.

    Its identity is its published database node, as every index read names it
    (``db:N``); its facts are the published ones. It is not the live catalog's
    structure -- ``DatabaseColumn`` and ``DatabaseParameter`` say that, and a caller
    wanting both associates them through their object and the member's name. How a
    member takes part in one lineage step (a transform's role) is that step's, never
    the member's.
    """

    #: The indexed object it belongs to.
    owner: IndexedDatabaseObject
    #: Its published database node, ``db:N``.
    node: str
    #: Its kind, as published: column, parameter, return, transform.
    member_kind: str
    #: Its name as published: a column's or parameter's name, a transform's key.
    name: str
    data_type: str = ""
    ordinal: int | None = None
    #: A parameter's published mode.
    mode: str = ""
    #: A transform's published expression.
    expression: str = ""
    #: What that expression is written in, as its provider read it (#1577).
    language: str = ""

    @property
    def identity(self) -> str:
        """Its canonical identity: its published database node."""
        return self.node

    def subject_reference(self) -> dict[str, Any]:
        """This member as a subject (#1955, #2149): its owning object's durable identity
        and its own kind and name -- never its publication-scoped database node
        (code_index_ids_are_publication_scoped)."""
        return {"kind": "indexed_database_member", "owner": self.owner.subject_reference(),
                "member_kind": self.member_kind, "name": self.name}

    def details(self) -> dict[str, Any]:
        """What the index publishes of it, as facts."""
        return {"member_kind": self.member_kind, "name": self.name,
                "object": self.owner.label, "object_type": self.owner.object_type,
                "data_type": self.data_type, "ordinal": self.ordinal, "mode": self.mode,
                "expression": self.expression, "language": self.language}


def _text(row: dict[str, Any], column: str) -> str:
    """A column as text; an absent or null value as empty."""
    value = row.get(column)
    return "" if value is None else str(value)
