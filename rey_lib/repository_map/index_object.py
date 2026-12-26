"""A code symbol as the published code index knows it: the canonical IndexObject (#1485, #1482).

The code index discovers and publishes symbols, their ownership, members,
relationships and source locations; this module discovers nothing. An
``IndexObject`` is the canonical object over those published facts, read by the
symbol's governed id through ``code.f_index_object`` -- bound in the control
procedure map as ``get_index_object`` and asked through the ``Control`` the
caller hands over, as :mod:`indexed_database_object`'s reads are. No statement
is written here; no source is parsed, no code inspected or run, no call resolved
and no ownership reconstructed: a qualified name is not an identity.

**What it knows, and how sure it is.** Every fact is the index's. Where the
index answers, the answer is kept -- ``PRESENT`` or confirmed ``ABSENT``; where
it does not publish a fact, the object says ``UNKNOWN`` and never infers it.
Property / accessor classification is not published yet (#1484): every
symbol's is ``UNKNOWN``, and an :class:`IndexProperty` is built only from a
published classification, never from a name, a decorator or a descriptor.

**The hierarchy (#1482).** ``IndexClass``, ``IndexCallable`` and ``IndexMember``
are ``IndexObject``\\ s; ``IndexFunction`` is an ``IndexCallable``;
``IndexMethod`` is both an ``IndexCallable`` and an ``IndexMember``;
``IndexProperty`` is an ``IndexMember``. A class-owned attribute is an
``IndexMember``. Every other published kind -- a variable no class owns, a
re-export, an interface, a type alias, an export -- is an ``IndexObject``
stating its kind.

**Two identities, never confused.** A symbol's identity is its governed
``code_symbol_id``. A class attribute is published apart (code.class_attribute)
with its OWN identity, ``code_class_attribute_id``, and its owning class: it is
no symbol and gets no symbol id. :class:`IndexIdentity` says which an object
has. An ``IndexMember`` built from a class attribute carries the attribute's
identity and facts; ``IndexClass.class_members`` lists a class's symbol members
and its class attributes together, each by its own identity. The publication
records only the immediate class body, so a class with no published attributes
does not have none: that is unknown.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from rey_lib.errors.error_utils import StateError

__all__ = [
    "CLASS_ATTRIBUTE", "CODE_SYMBOL", "IndexArgument", "IndexAssignment", "IndexCallable",
    "IndexCandidate", "IndexClaim", "IndexClass", "IndexClassAttribute", "IndexContainer",
    "IndexFreshness",
    "IndexFunction", "IndexIdentity",
    "IndexLocation",
    "IndexMember", "IndexMethod", "IndexObject", "IndexOwnedSymbol", "IndexParameter",
    "IndexProducerRelationship",
    "IndexProperty", "IndexRelationship", "IndexReturnSite", "Knowledge",
]

#: The two published identities an index object may have (#1485).
CODE_SYMBOL = "code_symbol"
CLASS_ATTRIBUTE = "class_attribute"


class Knowledge(str, Enum):
    """How much the index says about one fact: never collapsed into a guess."""

    #: The index publishes it.
    PRESENT = "present"
    #: The index publishes that there is none.
    ABSENT = "absent"
    #: The index does not publish it.
    UNKNOWN = "unknown"


#: The three states an observed freshness may state (A7); nothing else is accepted.
_FRESHNESS_STATES = ("current", "stale", "unknown")


@dataclass(frozen=True)
class IndexFreshness:
    """Whether the published index is current for a repository, as the caller OBSERVED it (A7).

    The caller that holds the IndexCodebase asks it for ``freshness()`` and supplies the
    answer; this reader states it and derives nothing, so there is one owner of freshness.
    It is labelled ``observed`` and is never the published revision metadata
    (:class:`IndexLocation`), which is labelled published and is not freshness.
    """

    state: str
    reason: str
    #: Always observed: what the caller saw now, as opposed to what the publication says.
    #: Not an argument, so no caller can construct a contradictory basis.
    basis: str = field(default="observed", init=False)

    def __post_init__(self) -> None:
        """Refuse a state the owner does not state."""
        if self.state not in _FRESHNESS_STATES:
            raise StateError(
                f"observed freshness is current, stale or unknown, not '{self.state}'.")

    @classmethod
    def from_observation(cls, observation: dict[str, Any] | None) -> IndexFreshness:
        """The freshness a caller observed (``IndexCodebase.freshness()``); unknown where the
        caller supplied none -- never inferred from what the publication states."""
        if observation is None:
            return _UNOBSERVED
        return cls(str(observation.get("state")), str(observation.get("reason") or ""))


#: What a read states when its caller supplied no observation.
_UNOBSERVED = IndexFreshness("unknown", "no observed freshness was supplied with this read")


@dataclass(frozen=True)
class IndexContainer:
    """One structural object of the published code index (#1773): a repository, a package
    (an indexed directory), a module (an indexed file) or a symbol, as the governed read
    ``code.f_object_map_structure_children`` states it -- never derived here.

    Its identity is its node id: ``repository:<key>``, ``package:<key>/<directory>``,
    ``module:<code_file_id>``, ``symbol:<code_symbol_id>``. Its counts are the read's: its
    immediate children, the symbols beneath it, and the relationships written in it that
    the index resolved and did not -- an unresolved one is only ever counted.
    """

    node_id: str
    kind: str
    label: str
    repository_key: str
    relative_path: str
    code_file_id: int | None
    code_symbol_id: int | None
    dotted_identity: str | None
    start_line: int | None
    language: str | None
    is_test: bool
    child_count: int
    symbol_count: int
    resolved_count: int
    unresolved_count: int
    #: The freshness its caller observed for its repository (A7); unknown where none was.
    freshness: IndexFreshness = _UNOBSERVED

    @classmethod
    def read(cls, row: dict[str, Any],
             freshness: dict[str, Any] | None = None) -> IndexContainer:
        """The container one row of the structure read states, with the freshness the caller
        observed for its repository (A7)."""
        return cls(
            freshness=IndexFreshness.from_observation(freshness),
            node_id=str(row["node_id"]), kind=str(row["node_kind"]), label=str(row["label"] or ""),
            repository_key=str(row["repository_key"] or ""),
            relative_path=str(row["relative_path"] or ""),
            code_file_id=row.get("code_file_id"), code_symbol_id=row.get("code_symbol_id"),
            dotted_identity=row.get("dotted_identity"), start_line=row.get("start_line"),
            language=row.get("language"), is_test=bool(row.get("is_test")),
            child_count=int(row.get("child_count") or 0),
            symbol_count=int(row.get("symbol_count") or 0),
            resolved_count=int(row.get("resolved_count") or 0),
            unresolved_count=int(row.get("unresolved_count") or 0))

    @property
    def opens(self) -> bool:
        """Whether it holds anything to show: its children, as the index counts them."""
        return self.child_count > 0

    def subject_reference(self) -> dict[str, Any]:
        """This structural object as a subject (#1955, #2149), by its durable identity: a
        symbol by its repository and dotted identity, a module by its repository and relative
        path, a repository or package by its node id (built from keys and paths) -- never a
        publication-scoped id (code_index_ids_are_publication_scoped)."""
        if self.code_symbol_id is not None:
            return {"kind": CODE_SYMBOL, "repository_key": self.repository_key,
                    "dotted_identity": self.dotted_identity}
        if self.code_file_id is not None:
            return {"kind": "code_file", "repository_key": self.repository_key,
                    "relative_path": self.relative_path}
        return {"kind": "code_structure", "node_id": self.node_id}


@dataclass(frozen=True)
class IndexLocation:
    """Where a symbol was declared, in the revision the index read: its provenance."""

    repository_key: str
    relative_path: str
    language: str
    revision: str
    working_tree_status: str
    start_line: int | None
    start_column: int | None
    end_line: int | None
    end_column: int | None
    #: The name token's position, as published.
    name_line: int | None
    name_column: int | None
    code_file_id: int | None
    repository_id: int | None


@dataclass(frozen=True)
class IndexIdentity:
    """Which published identity an index object has: a code symbol's or a class
    attribute's (#1485) -- the kind says which id this is, and the two never mix."""

    kind: str
    id: int



@dataclass(frozen=True)
class IndexOwnedSymbol:
    """A symbol the index publishes as owned by another: its id, kind, name and owner."""

    code_symbol_id: int
    symbol_kind: str
    name: str
    qualified_name: str
    start_line: int | None
    owner_code_symbol_id: int

    @property
    def identity(self) -> IndexIdentity:
        return IndexIdentity(CODE_SYMBOL, self.code_symbol_id)


@dataclass(frozen=True)
class IndexClassAttribute:
    """A class attribute as the index publishes it (code.class_attribute): one name bound
    directly in a class body, in written order -- its own identity, its owning class and
    its facts. No symbol, and no symbol id."""

    code_class_attribute_id: int
    owner_code_symbol_id: int
    name: str
    ordinal: int
    declaration_form: str
    is_annotated: bool
    has_default: bool
    is_optional: bool
    annotation: str | None
    modifiers: tuple[str, ...]
    #: Its default expression as written (#3045); None where it has none or the read
    #: does not state it.
    default_expression: str | None = None
    #: The comments associated with this attribute (#3046), as stored; empty where none.
    comments: tuple[IndexComment, ...] = ()

    @property
    def identity(self) -> IndexIdentity:
        return IndexIdentity(CLASS_ATTRIBUTE, self.code_class_attribute_id)


@dataclass(frozen=True)
class IndexParameter:
    """A declared parameter as the index publishes it (code.parameter_vw, #1642): its
    name, its place, its kind and its annotation exactly as written."""

    name: str
    ordinal: int
    parameter_kind: str
    has_default: bool
    is_optional: bool
    annotation: str | None
    #: Its default expression as published (#1968 A1-S1); None where it has none or the
    #: read does not state it.
    default_expression: str | None = None
    #: The comments associated with this parameter (#3046), as stored; empty where none.
    comments: tuple[IndexComment, ...] = ()


@dataclass(frozen=True)
class IndexArgument:
    """One argument of a published call (code.call_argument_vw, #1642): its place, its
    keyword where one is written, and the expression exactly as written -- never
    evaluated or resolved."""

    ordinal: int
    keyword: str | None
    argument_form: str
    argument_kind: str
    expression: str | None


@dataclass(frozen=True)
class IndexReturnSite:
    """One published return (code.return_site_vw, #1642): what it states it returns --
    a value's kind and, where it is a name chain, that chain."""

    ordinal: int
    source_line: int | None
    has_value: bool
    value_kind: str | None
    value_chain: str | None


@dataclass(frozen=True)
class IndexAssignment:
    """One published assignment target (code.assignment_vw, #1642). The index states no
    value source: what was assigned is unknown, never inferred."""

    source_line: int | None
    source_column: int | None
    target_kind: str
    target_chain: str
    attribute_name: str | None
    is_augmented: bool
    #: The comments associated with this assignment (#3046), as stored; empty where none.
    comments: tuple[IndexComment, ...] = ()


@dataclass(frozen=True)
class IndexComment:
    """One source comment associated with a symbol (code.comment_vw, #3046): its text and
    position exactly as stored, and whether it stood on its own line or trailed code.
    Nothing is interpreted: a comment is never read as documentation."""

    start_line: int
    start_column: int
    end_line: int
    end_column: int
    text: str
    comment_form: str


@dataclass(frozen=True)
class IndexDefinitionDocumentation:
    """What one semantic producer documents a symbol's definition as (#3047): the
    producer's own text, unsplit and in its order. None where it emitted none."""

    producer: str
    symbol: str
    documentation: tuple[str, ...] | None


@dataclass(frozen=True)
class IndexCandidate:
    """One ranked result of IndexObject.search (#3090): a published symbol or an active claim
    that shares words with a description. It is a candidate only and states no ownership or
    authority. An id that does not apply to its kind is None."""

    position: int
    rank: float
    kind: str
    code_symbol_id: int | None
    canonical_object_id: int | None
    object_identity_id: int | None
    repository_key: str | None
    relative_path: str | None
    qualified_name: str


@dataclass(frozen=True)
class IndexClaim:
    """One active canonical claim the symbol owns (#3087), with its object identity (A8)
    and the outcome the governed evaluation states for it. Nothing is re-evaluated here."""

    canonical_object_id: int
    object_identity_id: int
    responsibility: str
    public_seam: str
    must_not_bypass: str
    authority: str
    #: As code.canonical_object_evaluation_vw states them; None where the read states none.
    evaluation_outcome: str | None
    evaluation_reason: str | None


@dataclass(frozen=True)
class IndexProducerRelationship:
    """One relationship a semantic producer states from or to the symbol (#3081, #3087):
    its direction, the producer's four flags and its symbol text for the other end. An
    unresolved end is kept, with the resolution saying why, and is never guessed."""

    direction: str
    producer: str
    is_reference: bool
    is_implementation: bool
    is_type_definition: bool
    is_definition: bool
    resolution: str
    symbol: str
    other_code_symbol_id: int | None

    @property
    def other_knowledge(self) -> Knowledge:
        """Whether the index established the symbol at the other end."""
        return Knowledge.PRESENT if self.other_code_symbol_id is not None else Knowledge.UNKNOWN


@dataclass(frozen=True)
class IndexRelationship:
    """One published relationship, as code.relationship_vw states it.

    The relationship authority stays the index (code.relationship, resolved once at
    publish): an unresolved relationship is kept with the resolution saying why,
    and its target is unknown -- never guessed.
    """

    code_relationship_id: int
    edge_kind: str
    source_code_symbol_id: int | None
    target_code_symbol_id: int | None
    target_code_file_id: int | None
    source_identity: str
    target_identity: str
    to_reference: str
    target_kind: str
    resolution: str
    is_resolved: bool
    is_test: bool
    source_line: int | None
    source_column: int | None
    #: The call's own edge, its published arguments and its resolved target's declared
    #: parameters (#1642); empty where the read does not state them.
    code_edge_id: int | None = None
    arguments: tuple[IndexArgument, ...] = ()
    target_parameters: tuple[IndexParameter, ...] = ()
    #: How an attribute reference is used where it is written -- load, store or delete
    #: (#3049) -- and whether the one store also reads (an augmented assignment). None
    #: where the relationship is not an attribute use or the read does not state them.
    access_role: str | None = None
    is_augmented_write: bool | None = None

    @property
    def target_knowledge(self) -> Knowledge:
        """Whether the index established the symbol this relationship reaches."""
        return Knowledge.PRESENT if self.target_code_symbol_id is not None else Knowledge.UNKNOWN


@dataclass(frozen=True)
class IndexObject:
    """One published code symbol -- or, as an IndexMember, one published class attribute:
    identity, provenance, owner, members, relationships."""

    #: The governed symbol identity, unique where a qualified name is not; None for a
    #: class attribute, which has none (its identity is code_class_attribute_id).
    code_symbol_id: int | None
    symbol_kind: str
    name: str
    qualified_name: str
    dotted_identity: str
    is_public: bool | None
    location: IndexLocation
    returns_annotation: str | None
    is_generator: bool | None
    #: The owning symbol's id and kind; None where the index publishes no owner.
    owner_code_symbol_id: int | None
    owner_symbol_kind: str | None
    #: The symbols the index publishes as owned by it, in declaration order.
    members: tuple[IndexOwnedSymbol, ...]
    #: Its published relationships: from it, and to it.
    outgoing: tuple[IndexRelationship, ...]
    incoming: tuple[IndexRelationship, ...]
    #: A class's published class attributes, in written order (#1485).
    class_attributes: tuple[IndexClassAttribute, ...] = ()
    #: A class attribute's own identity, where this object is one; None for a symbol.
    code_class_attribute_id: int | None = None
    #: Its published Python facts (#1642): declared parameters, return sites and
    #: assignment targets -- and whether the read it came from states them at all.
    parameters: tuple[IndexParameter, ...] = ()
    return_sites: tuple[IndexReturnSite, ...] = ()
    assignments: tuple[IndexAssignment, ...] = ()
    data_facts_published: bool = False
    #: Its own docstring, raw, as published (#1968 A1-S1); None where it has none or the
    #: read does not state it.
    docstring: str | None = None
    #: Its own declaration facts as written (#3045, #3048): whether it is written async,
    #: its decorators in order, and a Python class's keyword arguments. None where the
    #: language has none or the read does not state them -- unknown, never empty.
    is_async: bool | None = None
    decorators: tuple[str, ...] | None = None
    class_keywords: tuple[str, ...] | None = None
    #: The comments associated with this symbol (#3046) and what each semantic producer
    #: documents its definition as (#3047), as stored. File-level and repository-level
    #: facts, such as the module docstring, belong to their own object and are not here.
    comments: tuple[IndexComment, ...] = ()
    definition_documentation: tuple[IndexDefinitionDocumentation, ...] = ()
    #: The freshness its caller observed for its repository (A7), labelled observed; unknown
    #: where none was supplied. Distinct from ``location.revision``, which is published.
    freshness: IndexFreshness = _UNOBSERVED
    #: The active claims it owns and the producer relationships from and to it (#3087), and
    #: whether the read it came from states each at all.
    claims: tuple[IndexClaim, ...] = ()
    claims_published: bool = False
    producer_relationships: tuple[IndexProducerRelationship, ...] = ()
    producer_relationships_published: bool = False

    @property
    def claims_knowledge(self) -> Knowledge:
        """The claims it owns: unknown where the read does not carry them."""
        if not self.claims_published:
            return Knowledge.UNKNOWN
        return Knowledge.PRESENT if self.claims else Knowledge.ABSENT

    @property
    def producer_relationships_knowledge(self) -> Knowledge:
        """Its producer relationships: unknown where the read does not carry them."""
        if not self.producer_relationships_published:
            return Knowledge.UNKNOWN
        return Knowledge.PRESENT if self.producer_relationships else Knowledge.ABSENT

    @property
    def data_facts_knowledge(self) -> Knowledge:
        """Its parameters, returns, assignments and call arguments (#1642): what the read
        states; a read that does not carry them leaves them unknown, never absent."""
        return Knowledge.PRESENT if self.data_facts_published else Knowledge.UNKNOWN

    @property
    def identity(self) -> IndexIdentity:
        """Its published identity: a class attribute's, or a code symbol's."""
        if self.code_class_attribute_id is not None:
            return IndexIdentity(CLASS_ATTRIBUTE, self.code_class_attribute_id)
        return IndexIdentity(CODE_SYMBOL, int(self.code_symbol_id or 0))

    def subject_reference(self) -> dict[str, Any]:
        """This published object as a subject (#1955, #2149): its durable identity -- its
        repository and its dotted identity -- never its publication-scoped id
        (code_index_ids_are_publication_scoped)."""
        return {"kind": CLASS_ATTRIBUTE if self.code_class_attribute_id is not None else CODE_SYMBOL,
                "repository_key": self.location.repository_key,
                "dotted_identity": self.dotted_identity}

    @property
    def owner_knowledge(self) -> Knowledge:
        """Its owner: the index publishes every symbol's owner, so none is confirmed absent."""
        return Knowledge.PRESENT if self.owner_code_symbol_id is not None else Knowledge.ABSENT

    @property
    def members_knowledge(self) -> Knowledge:
        """Its members: the index publishes every symbol's owner, so none is confirmed
        absent -- for a symbol. A class attribute's members are not published: unknown."""
        if self.code_symbol_id is None:
            return Knowledge.UNKNOWN
        return Knowledge.PRESENT if self.members else Knowledge.ABSENT

    @property
    def relationships_knowledge(self) -> Knowledge:
        """Its relationships: published for every symbol, so none is confirmed absent; not
        published for a class attribute: unknown."""
        if self.code_symbol_id is None:
            return Knowledge.UNKNOWN
        return Knowledge.PRESENT if self.outgoing or self.incoming else Knowledge.ABSENT

    @property
    def property_classification(self) -> Knowledge:
        """Whether it is a property: not published (#1484), so unknown -- never inferred."""
        return Knowledge.UNKNOWN

    @classmethod
    def search(cls, control: Any, text: str, limit: int) -> tuple[IndexCandidate, ...]:
        """The published symbols and active claims most likely relevant to ``text``, best first
        (#3090), as code.f_index_object_search ranks them. Candidates only: none is an owner.

        Raises ValueError where ``limit`` is outside 1 to 100.
        """
        if not 1 <= limit <= 100:
            raise ValueError(f"a search limit is from 1 to 100, not {limit}")
        return tuple(IndexCandidate(
            position=int(row["position"]), rank=float(row["rank"]), kind=row["kind"],
            code_symbol_id=row.get("code_symbol_id"),
            canonical_object_id=row.get("canonical_object_id"),
            object_identity_id=row.get("object_identity_id"),
            repository_key=row.get("repository_key"), relative_path=row.get("relative_path"),
            qualified_name=row["qualified_name"],
        ) for row in control.search_index_objects(text, limit))

    @classmethod
    def read(cls, control: Any, code_symbol_id: int,
             freshness: dict[str, Any] | None = None) -> IndexObject | None:
        """The published symbol with this id, as its concrete type; None where none is.

        The type is the index's answer -- its published kind and owner -- never a name's.
        ``freshness`` is what the caller observed (``IndexCodebase.freshness()``, A7).
        """
        row = control.index_object(code_symbol_id)
        if row is None:
            return None
        return cls.from_row(row, freshness)

    @classmethod
    def from_row(cls, row: dict[str, Any],
                 freshness: dict[str, Any] | None = None) -> IndexObject:
        """The published symbol a governed read states in ``row`` -- code.f_index_object's
        facts by its names, as another read may carry them for its symbols (#1561) -- as
        its concrete type: the index's answer, its published kind and owner. The freshness
        is the caller's observation (A7), stated beside the published facts, never derived
        from them."""
        built = _type_of(row)._from_row(row)
        return replace(built, freshness=IndexFreshness.from_observation(freshness))

    @classmethod
    def _from_row(cls, row: dict[str, Any]) -> IndexObject:
        """Build this type from the governed read's row, its facts exactly as published."""
        return cls(
            code_symbol_id=int(row["code_symbol_id"]),
            symbol_kind=_text(row, "symbol_kind"),
            name=_text(row, "name"),
            qualified_name=_text(row, "qualified_name"),
            dotted_identity=_text(row, "dotted_identity"),
            is_public=row.get("is_public"),
            location=IndexLocation(
                repository_key=_text(row, "repository_key"),
                relative_path=_text(row, "relative_path"),
                language=_text(row, "language"),
                revision=_text(row, "revision"),
                working_tree_status=_text(row, "working_tree_status"),
                start_line=row.get("start_line"), start_column=row.get("start_column"),
                end_line=row.get("end_line"), end_column=row.get("end_column"),
                name_line=row.get("name_line"), name_column=row.get("name_column"),
                code_file_id=row.get("code_file_id"), repository_id=row.get("repository_id"),
            ),
            returns_annotation=row.get("returns_annotation"),
            is_generator=row.get("is_generator"),
            owner_code_symbol_id=row.get("owner_code_symbol_id"),
            owner_symbol_kind=row.get("owner_symbol_kind"),
            members=tuple(IndexOwnedSymbol(
                code_symbol_id=int(one["code_symbol_id"]), symbol_kind=_text(one, "symbol_kind"),
                name=_text(one, "name"), qualified_name=_text(one, "qualified_name"),
                start_line=one.get("start_line"),
                owner_code_symbol_id=int(row["code_symbol_id"]),
            ) for one in row.get("members") or ()),
            outgoing=tuple(_relationship(one) for one in row.get("outgoing") or ()),
            incoming=tuple(_relationship(one) for one in row.get("incoming") or ()),
            class_attributes=tuple(IndexClassAttribute(
                code_class_attribute_id=int(one["code_class_attribute_id"]),
                owner_code_symbol_id=int(row["code_symbol_id"]),
                name=_text(one, "name"), ordinal=int(one["ordinal"]),
                declaration_form=_text(one, "declaration_form"),
                is_annotated=bool(one.get("is_annotated")),
                has_default=bool(one.get("has_default")),
                is_optional=bool(one.get("is_optional")),
                annotation=one.get("annotation"),
                modifiers=tuple(str(word) for word in one.get("modifiers") or ()),
                default_expression=one.get("default_expression"),
                comments=_comments(one),
            ) for one in row.get("class_attributes") or ()),
            parameters=tuple(_parameter(one) for one in row.get("parameters") or ()),
            return_sites=tuple(IndexReturnSite(
                ordinal=int(one["ordinal"]), source_line=one.get("source_line"),
                has_value=bool(one.get("has_value")), value_kind=one.get("value_kind"),
                value_chain=one.get("value_chain"),
            ) for one in row.get("return_sites") or ()),
            assignments=tuple(IndexAssignment(
                source_line=one.get("source_line"), source_column=one.get("source_column"),
                target_kind=_text(one, "target_kind"), target_chain=_text(one, "target_chain"),
                attribute_name=one.get("attribute_name"),
                is_augmented=bool(one.get("is_augmented")),
                comments=_comments(one),
            ) for one in row.get("assignments") or ()),
            # The read states its Python facts (#1642) when it carries them at all.
            data_facts_published="parameters" in row,
            docstring=row.get("docstring"),
            is_async=row.get("is_async"),
            decorators=_words(row.get("decorators")),
            class_keywords=_words(row.get("class_keywords")),
            comments=_comments(row),
            definition_documentation=tuple(IndexDefinitionDocumentation(
                producer=_text(one, "producer"), symbol=_text(one, "symbol"),
                documentation=_words(one.get("documentation")),
            ) for one in row.get("definition_documentation") or ()),
            claims=tuple(IndexClaim(
                canonical_object_id=int(one["canonical_object_id"]),
                object_identity_id=int(one["object_identity_id"]),
                responsibility=_text(one, "responsibility"),
                public_seam=_text(one, "public_seam"),
                must_not_bypass=_text(one, "must_not_bypass"),
                authority=_text(one, "authority"),
                evaluation_outcome=one.get("evaluation_outcome"),
                evaluation_reason=one.get("evaluation_reason"),
            ) for one in row.get("claims") or ()),
            claims_published="claims" in row,
            producer_relationships=tuple(IndexProducerRelationship(
                direction=_text(one, "direction"), producer=_text(one, "producer"),
                is_reference=bool(one.get("is_reference")),
                is_implementation=bool(one.get("is_implementation")),
                is_type_definition=bool(one.get("is_type_definition")),
                is_definition=bool(one.get("is_definition")),
                resolution=_text(one, "resolution"), symbol=_text(one, "symbol"),
                other_code_symbol_id=one.get("other_code_symbol_id"),
            ) for one in row.get("producer_relationships") or ()),
            producer_relationships_published="producer_relationships" in row,
        )


@dataclass(frozen=True)
class IndexClass(IndexObject):
    """A published class: the owner of its members."""

    @property
    def class_members(self) -> tuple[IndexOwnedSymbol | IndexClassAttribute, ...]:
        """Its canonical members (#1485): the symbols published as owned by it -- its
        methods -- then its published class attributes, each by its own identity. Their
        order across the two is not published (an attribute states no line): each keeps
        its own published order."""
        return (*self.members, *self.class_attributes)

    @property
    def attribute_members(self) -> tuple[IndexMember, ...]:
        """Its published class attributes as IndexMembers, each with its own identity."""
        return tuple(IndexMember.from_class_attribute(self, one) for one in self.class_attributes)

    @property
    def class_attributes_knowledge(self) -> Knowledge:
        """Its class attributes: published ones are present; none published is NOT none --
        only the immediate class body is recorded -- so that is unknown."""
        return Knowledge.PRESENT if self.class_attributes else Knowledge.UNKNOWN

    def member_dotted_identity(self, member: IndexOwnedSymbol) -> str:
        """One of its owned members' dotted identity (#1489), from canonical ownership and
        qualified names: its own dotted identity less its qualified name -- the module
        both are in -- then the member's qualified name. Verified against every published
        class member (7220 of 7220) when it was introduced; never guessed.

        Raises:
            ValueError: When the member is not owned by this class, or its own dotted
                identity does not end with its qualified name, so the module is unknown.
        """
        if member.owner_code_symbol_id != self.code_symbol_id or member not in self.members:
            raise ValueError(f"{member.qualified_name!r} is no owned member of "
                             f"{self.qualified_name!r}")
        if not self.dotted_identity.endswith(f".{self.qualified_name}"):
            raise ValueError(f"the dotted identity {self.dotted_identity!r} does not end with "
                             f"{self.qualified_name!r}: its module is not established")
        module = self.dotted_identity[:-len(self.qualified_name)]
        return f"{module}{member.qualified_name}"


@dataclass(frozen=True)
class IndexCallable(IndexObject):
    """A published callable: its returns annotation and generator flag as published."""


@dataclass(frozen=True)
class IndexMember(IndexObject):
    """A member of a class, owned by it: a symbol the index publishes as owned by the
    class, or one of its published class attributes (#1485) -- with its own identity."""

    #: The published class attribute this member is, where it is one.
    attribute: IndexClassAttribute | None = None

    @classmethod
    def from_class_attribute(cls, owner: IndexClass,
                             attribute: IndexClassAttribute) -> IndexMember:
        """A published class attribute as an IndexMember of its class (#1485).

        Its identity is the attribute's own -- no symbol id is made for it, and no
        symbol kind, qualified name or dotted identity, which the publication does not
        state for an attribute and are never composed from names; its name is the
        attribute's as written; its owner is the class; its provenance is the class's
        declaration file and revision, with no line (none is published). Its members
        and relationships are not published: unknown, never empty by assumption.
        """
        if attribute.owner_code_symbol_id != owner.code_symbol_id:
            raise ValueError(
                f"class attribute {attribute.code_class_attribute_id} is owned by symbol "
                f"{attribute.owner_code_symbol_id}, not {owner.code_symbol_id}")
        place = owner.location
        return cls(
            code_symbol_id=None, symbol_kind="", name=attribute.name,
            qualified_name="", dotted_identity="", is_public=None,
            location=IndexLocation(
                repository_key=place.repository_key, relative_path=place.relative_path,
                language=place.language, revision=place.revision,
                working_tree_status=place.working_tree_status,
                start_line=None, start_column=None, end_line=None, end_column=None,
                name_line=None, name_column=None,
                code_file_id=place.code_file_id, repository_id=place.repository_id,
            ),
            returns_annotation=None, is_generator=None,
            owner_code_symbol_id=owner.code_symbol_id, owner_symbol_kind=owner.symbol_kind,
            members=(), outgoing=(), incoming=(),
            code_class_attribute_id=attribute.code_class_attribute_id, attribute=attribute,
        )


@dataclass(frozen=True)
class IndexFunction(IndexCallable):
    """A published function no class owns."""


@dataclass(frozen=True)
class IndexMethod(IndexCallable, IndexMember):
    """A published method: a callable and a member of its class."""


@dataclass(frozen=True)
class IndexProperty(IndexMember):
    """A property of its class -- built only from a published classification (#1484)."""


#: The concrete type of each published kind the hierarchy specialises (#1482). Any
#: other kind is an IndexObject stating its kind.
_KINDS: dict[str, type[IndexObject]] = {
    "class": IndexClass,
    "function": IndexFunction,
    "method": IndexMethod,
}
#: The published owner kind that makes an attribute a member.
_CLASS = "class"
#: The published kind of an attribute.
_VARIABLE = "variable"


def _type_of(row: dict[str, Any]) -> type[IndexObject]:
    """The concrete type a published symbol is, from its published kind and owner."""
    kind = _text(row, "symbol_kind")
    if kind == _VARIABLE and row.get("owner_symbol_kind") == _CLASS:
        return IndexMember
    return _KINDS.get(kind, IndexObject)


def _relationship(one: dict[str, Any]) -> IndexRelationship:
    return IndexRelationship(
        code_relationship_id=int(one["code_relationship_id"]),
        edge_kind=_text(one, "edge_kind"),
        source_code_symbol_id=one.get("source_code_symbol_id"),
        target_code_symbol_id=one.get("target_code_symbol_id"),
        target_code_file_id=one.get("target_code_file_id"),
        source_identity=_text(one, "source_identity"),
        target_identity=_text(one, "target_identity"),
        to_reference=_text(one, "to_reference"),
        target_kind=_text(one, "target_kind"),
        resolution=_text(one, "resolution"),
        is_resolved=bool(one.get("is_resolved")),
        is_test=bool(one.get("is_test")),
        source_line=one.get("source_line"),
        source_column=one.get("source_column"),
        code_edge_id=one.get("code_edge_id"),
        arguments=tuple(IndexArgument(
            ordinal=int(arg["ordinal"]), keyword=arg.get("keyword"),
            argument_form=_text(arg, "argument_form"), argument_kind=_text(arg, "argument_kind"),
            expression=arg.get("expression"),
        ) for arg in one.get("arguments") or ()),
        target_parameters=tuple(_parameter(each) for each in one.get("target_parameters") or ()),
        access_role=one.get("access_role"),
        is_augmented_write=one.get("is_augmented_write"),
    )


def _words(value: Any) -> tuple[str, ...] | None:
    """A list of texts as published; None where the read states none (never empty by
    assumption)."""
    return None if value is None else tuple(str(each) for each in value)


def _parameter(one: dict[str, Any]) -> IndexParameter:
    """A declared parameter as the read states it (#1642)."""
    return IndexParameter(
        name=_text(one, "name"), ordinal=int(one["ordinal"]),
        parameter_kind=_text(one, "parameter_kind"), has_default=bool(one.get("has_default")),
        is_optional=bool(one.get("is_optional")), annotation=one.get("annotation"),
        default_expression=one.get("default_expression"),
        comments=_comments(one),
    )


def _comments(one: dict[str, Any]) -> tuple[IndexComment, ...]:
    """The comments a published fact carries (#3046), as stored; empty where it states none."""
    return tuple(IndexComment(
        start_line=int(each["start_line"]), start_column=int(each["start_column"]),
        end_line=int(each["end_line"]), end_column=int(each["end_column"]),
        text=_text(each, "text"), comment_form=_text(each, "comment_form"),
    ) for each in one.get("comments") or ())


def _text(row: dict[str, Any], key: str) -> str:
    """A text fact as published; empty where the index states none."""
    value = row.get(key)
    return "" if value is None else str(value)
