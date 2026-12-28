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

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from rey_lib.errors.error_utils import StateError
from rey_lib.repository_map.indexed_database_object import IndexedDatabaseObject
from rey_lib.repository_map.records import (
    EDGE_KIND_BACKEND_STRING_REFERENCE, EDGE_KIND_CALL, EDGE_KIND_GLOBAL_REFERENCE,
    EDGE_KIND_IMPLEMENTS, EDGE_KIND_IMPORT, EDGE_KIND_INHERITS, EDGE_KIND_INTERNAL_CALL,
    EDGE_KIND_PROPERTY_ACCESS, EDGE_KIND_RE_EXPORT, EDGE_KIND_REGISTRATION,
    EDGE_KIND_TEMPLATE_LOAD,
)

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

    @classmethod
    def of_file(cls, row: dict[str, Any]) -> IndexContainer:
        """The module one row of code.f_index_files states (#3200)."""
        path = str(row["relative_path"])
        return cls(
            node_id=f"module:{row['code_file_id']}", kind="module",
            label=path.rsplit("/", 1)[-1], repository_key=str(row["repository_key"]),
            relative_path=path, code_file_id=row["code_file_id"], code_symbol_id=None,
            dotted_identity=None, start_line=None, language=row.get("language"),
            is_test=bool(row.get("is_test")), child_count=0, symbol_count=0,
            resolved_count=0, unresolved_count=0)

    @classmethod
    def resolve(cls, control: Any, reference: dict[str, Any]) -> dict[str, Any] | None:
        """The file, package or repository one reference names, with its files; None where
        the index holds none."""
        if reference["kind"] == "code_file":
            repository, path = reference["repository_key"], reference["relative_path"]
            rows = [row for row in control.index_files(repository, path)
                    if row["relative_path"] == path]
            if not rows:
                return None
            return {"kind": "code_file", "reference": cls.of_file(rows[0]).subject_reference(),
                    "row": rows[0], "files": [rows[0]], "repository_key": repository,
                    "location": {"repository_key": repository, "path": path}}
        node = str(reference["node_id"])
        repository, _, path = node.split(":", 1)[1].partition("/")
        rows = control.index_files(repository, path)
        if path:
            rows = [row for row in rows if str(row["relative_path"]).startswith(f"{path}/")]
        if not rows:
            return None
        return {"kind": "code_structure",
                "reference": {"kind": "code_structure", "node_id": node}, "row": None,
                "files": rows, "repository_key": repository, "path": path,
                "location": {"repository_key": repository, "path": path}}

    @classmethod
    def section_items(cls, control: Any, subject: dict[str, Any], section: str,
                      include_tests: bool) -> tuple[str, list[dict[str, Any]]]:
        """One section of a file, package or repository, read only for that section."""
        if subject["kind"] == "code_file":
            row = subject["row"]
            if section == "documentation":
                items = []
                if row.get("module_docstring"):
                    items.append({"kind": "docstring", "text": row["module_docstring"]})
                items += [IndexObject.comment_item(one) for one in
                          control.index_comments(row["code_file_id"], 1, 2147483647)]
                return ("present" if items else "absent"), items
            if section == "members":
                items = [IndexObject.member_item(one) for one in
                         control.index_members(None, [row["code_file_id"]])]
                return ("present" if items else "absent"), items
            return "unknown", []
        if section != "members":
            return "unknown", []
        items = []
        for one in control.object_map_structure_children(
                [subject["reference"]["node_id"]], include_tests):
            child = cls.read(one)
            items.append({"object": child.subject_reference(), "kind": child.kind,
                          "label": child.label, "children": child.child_count,
                          "symbols": child.symbol_count})
        direct = [row["code_file_id"] for row in subject["files"]
                  if str(row["relative_path"]).rpartition("/")[0] == subject["path"]
                  and (include_tests or not row.get("is_test"))]
        if direct:
            items += [IndexObject.member_item(one)
                      for one in control.index_members(None, direct)]
        return ("present" if items else "absent"), items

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

    #: The accepted requests of the three reads (SQ 3961 section 6, SQ 4003), stated once.
    _KEYS = {
        "find": ("name", "text", "repository_key", "kinds", "include_tests", "limit", "offset"),
        "sections": ("object", "sections", "limit", "offset", "fragment"),
        "references": ("object", "direction", "kinds", "include_tests", "limit", "offset",
                       "group", "part", "fragment"),
    }
    _SECTIONS = ("signature", "documentation", "members", "behaviour", "claims", "coverage")
    _DEFAULT_SECTIONS = ("signature", "documentation", "coverage")
    #: Each object kind: the keys it requires, and those it may carry.
    _OBJECTS = {
        "code_symbol": (("repository_key", "dotted_identity"), ("accessor",)),
        "code_file": (("repository_key", "relative_path"), ()),
        "code_structure": (("node_id",), ()),
        "class_attribute": (("owner", "name"), ()),
        "indexed_database_object": (("schema", "name", "object_type"),
                                    ("signature", "source")),
        "indexed_database_member": (("owner", "member_kind", "name"), ()),
    }
    _EDGE_KINDS = (
        EDGE_KIND_CALL, EDGE_KIND_INTERNAL_CALL, EDGE_KIND_INHERITS, EDGE_KIND_IMPLEMENTS,
        EDGE_KIND_IMPORT, EDGE_KIND_RE_EXPORT, EDGE_KIND_PROPERTY_ACCESS,
        EDGE_KIND_GLOBAL_REFERENCE, EDGE_KIND_REGISTRATION, EDGE_KIND_TEMPLATE_LOAD,
        EDGE_KIND_BACKEND_STRING_REFERENCE)
    #: Producer implementation relationships, asked as a kind.
    _PRODUCER_KIND = "implementation"
    _DATABASE_KINDS = ("call", "derivation_input", "derivation_output", "foreign_key",
                       "read", "reference", "trigger", "write")
    #: A class attribute's published occurrences, asked as a kind.
    _ATTRIBUTE_KIND = "attribute_reference"
    #: Procedure-map bindings, asked as a kind.
    _BINDING_KIND = "binding"
    #: The object kind that owns an object with an owner.
    _OWNERS = {"class_attribute": CODE_SYMBOL,
               "indexed_database_member": "indexed_database_object"}
    #: The published kinds a find candidate can have.
    _FIND_KINDS = (
        "class", "export", "function", "interface", "method", "re_export", "type_alias",
        "variable", "file", "procedure", "sequence", "table", "temp", "trigger", "view")
    #: Loop step texts that state no header (#3203).
    _HEADLESS_LOOPS = (None, "", "for next", "while", "for_statement", "while_statement")
    #: The limits (SQ 4003 section 4).
    _ANSWER_LIMIT = 20000
    _SECTION_LIMIT = 500
    _REFERENCE_LIMIT, _REFERENCE_MAXIMUM = 25, 100
    _FIND_LIMIT, _FIND_MAXIMUM = 10, 50
    _UNRESOLVED_ITEMS, _UNRESOLVED_CHARACTERS = 10, 5200
    _BY_FILE_CHARACTERS = 10000
    _FRAGMENT_CHARACTERS = 8000
    _TEXT_CANDIDATES = 100
    _AMBIGUOUS_CANDIDATES = 30
    #: The largest offset a read's integer parameter takes.
    _OFFSET_MAXIMUM = 2 ** 31 - 1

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
        return {"kind": CODE_SYMBOL,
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

    # -- the request (#3200) -------------------------------------------------------------

    @classmethod
    def _invalid(cls, named: str, note: str) -> dict[str, Any]:
        """The answer to a request with a wrong key, section or value: it names it."""
        return {"status": "invalid_request", "invalid": named, "note": note}

    @classmethod
    def _checked(cls, read: str, request: dict[str, Any]) -> dict[str, Any] | None:
        """None where the request is valid; the refusing answer otherwise. Reads nothing."""
        if not isinstance(request, Mapping):
            return cls._invalid("request", "a request is a set of keys and values")
        for key in request:
            if key not in cls._KEYS[read]:
                return cls._invalid(key, f"'{key}' is not a key of this request")
        maximum = {"find": cls._FIND_MAXIMUM, "sections": cls._SECTION_LIMIT,
                   "references": cls._REFERENCE_MAXIMUM}[read]
        for key, low, high in (("limit", 1, maximum), ("offset", 0, cls._OFFSET_MAXIMUM),
                               ("fragment", 1, None)):
            if key not in request:
                continue
            value = request[key]
            if type(value) is not int or value < low or (high is not None and value > high):
                return cls._invalid(key, f"'{key}' is outside its range")
        if not isinstance(request.get("include_tests", False), bool):
            return cls._invalid("include_tests", "'include_tests' is true or false")
        for key in ("kinds", "sections"):
            value = request.get(key, [])
            if not isinstance(value, (list, tuple)) or not all(
                    isinstance(one, str) for one in value):
                return cls._invalid(key, f"'{key}' is a list of names")
        for key in ("repository_key", "name", "text"):
            if key in request and not (
                    isinstance(request[key], str) and request[key].strip()
                    and "\x00" not in request[key]):
                return cls._invalid(key, f"'{key}' is a non-empty text")
        if read == "find":
            given = [key for key in ("name", "text") if key in request]
            if len(given) != 1:
                return cls._invalid(given[-1] if given else "name",
                                    "give exactly one of 'name' or 'text'")
            for kind in request.get("kinds", []):
                if kind not in cls._FIND_KINDS:
                    return cls._invalid(kind, f"'{kind}' is not a kind of object")
            return None
        refused = cls._checked_object(request.get("object"))
        if refused:
            return refused
        if read == "references":
            return cls._checked_references(request)
        names = request.get("sections", cls._DEFAULT_SECTIONS)
        for name in names:
            if name not in cls._SECTIONS:
                return cls._invalid(str(name), f"'{name}' is not a section")
        if "offset" in request and len(names) != 1:
            return cls._invalid("offset", "'offset' needs exactly one section")
        if "fragment" in request and not (
                len(names) == 1 and request.get("limit") == 1 and "offset" in request):
            return cls._invalid("fragment",
                                "'fragment' needs one section, limit 1 and an offset")
        return None

    @classmethod
    def _checked_object(cls, reference: Any) -> dict[str, Any] | None:
        """None where the object reference has a known kind, its keys, values that are
        texts, and an owner of the kind it needs."""
        kind = reference.get("kind") if isinstance(reference, Mapping) else None
        if not isinstance(kind, str) or kind not in cls._OBJECTS:
            return cls._invalid("kind", "'object' names no known kind of object")
        required, optional = cls._OBJECTS[kind]
        for key in required:
            if not reference.get(key):
                return cls._invalid(key, f"the object needs '{key}'")
        for key, value in reference.items():
            if key not in ("kind", *required, *optional):
                return cls._invalid(key, f"'{key}' is not a key of this object")
            absent = key in ("accessor", "source") and value is None
            if key != "owner" and not absent and not (
                    isinstance(value, str) and "\x00" not in value):
                return cls._invalid(key, f"'{key}' is a text")
        if reference.get("accessor") not in (None, "getter", "setter", "deleter"):
            return cls._invalid("accessor", "'accessor' is getter, setter or deleter")
        if "owner" in reference:
            owner = reference["owner"]
            if not isinstance(owner, Mapping) or owner.get("kind") != cls._OWNERS[kind]:
                return cls._invalid("owner", f"the owner is a {cls._OWNERS[kind]} reference")
            return cls._checked_object(owner)
        if kind == "code_structure" and not reference["node_id"].startswith(
                ("package:", "repository:")):
            return cls._invalid("node_id", "only package: and repository: are accepted")
        return None

    @classmethod
    def _checked_references(cls, request: dict[str, Any]) -> dict[str, Any] | None:
        """The values only a references request has."""
        if request.get("direction") not in ("incoming", "outgoing"):
            return cls._invalid(str(request.get("direction") or "direction"),
                                "'direction' is incoming or outgoing")
        if request.get("group") not in (None, "object", "file"):
            return cls._invalid("group", "'group' is object or file")
        if request.get("part") not in (None, "resolved", "unresolved"):
            return cls._invalid("part", "'part' is resolved or unresolved")
        if request.get("group") and request.get("part") == "unresolved":
            return cls._invalid("group", "unresolved references are never grouped")
        subject = request["object"]["kind"]
        database = subject.startswith("indexed_database")
        if database and request.get("group") == "file":
            return cls._invalid("group", "database references are not written in files")
        if (database or subject == CLASS_ATTRIBUTE) and request.get("part") == "unresolved":
            return cls._invalid("part", "this object has no unresolved references")
        if subject == "indexed_database_member":
            known: tuple[str, ...] = cls._DATABASE_KINDS
        elif database:
            known = (*cls._DATABASE_KINDS, cls._BINDING_KIND)
        elif subject == CLASS_ATTRIBUTE:
            known = (cls._ATTRIBUTE_KIND,)
        elif subject == CODE_SYMBOL:
            known = (*cls._EDGE_KINDS, cls._PRODUCER_KIND, cls._BINDING_KIND)
        else:
            known = (*cls._EDGE_KINDS, cls._BINDING_KIND)
        for kind in request.get("kinds", []):
            if kind not in known:
                return cls._invalid(kind, f"'{kind}' is not a reference kind of this object")
        if "fragment" in request and not (
                request.get("limit") == 1 and "offset" in request
                and request.get("part") is not None):
            return cls._invalid("fragment", "'fragment' needs a part, limit 1 and an offset")
        return None

    # -- references to published rows ----------------------------------------------------

    @classmethod
    def from_symbol(cls, row: dict[str, Any]) -> IndexObject:
        """The published symbol one row of code.symbol_vw states, without its facts."""
        location = IndexLocation(
            repository_key=str(row["repository_key"]), relative_path=str(row["relative_path"]),
            language=str(row.get("language") or ""), revision=str(row.get("revision") or ""),
            working_tree_status=str(row.get("working_tree_status") or ""),
            start_line=row.get("start_line"), start_column=row.get("start_column"),
            end_line=row.get("end_line"), end_column=row.get("end_column"),
            name_line=row.get("name_line"), name_column=row.get("name_column"),
            code_file_id=row.get("code_file_id"), repository_id=row.get("repository_id"))
        return cls(
            code_symbol_id=row["code_symbol_id"], symbol_kind=str(row["symbol_kind"]),
            name=str(row["name"]), qualified_name=str(row["qualified_name"]),
            dotted_identity=str(row["dotted_identity"]), is_public=row.get("is_public"),
            location=location, returns_annotation=row.get("returns_annotation"),
            is_generator=row.get("is_generator"),
            owner_code_symbol_id=row.get("parent_code_symbol_id"), owner_symbol_kind=None,
            members=(), outgoing=(), incoming=())

    @classmethod
    def _accessor(cls, row: dict[str, Any]) -> str | None:
        """getter, setter or deleter as the published decorators declare it, or none."""
        for decorator in row.get("decorators") or ():
            if decorator in ("property", "cached_property", "functools.cached_property"):
                return "getter"
            for accessor in ("setter", "deleter"):
                if str(decorator).endswith(f".{accessor}"):
                    return accessor
        return None

    @classmethod
    def _reference_of(cls, row: dict[str, Any]) -> dict[str, Any]:
        """The reference of one published symbol row, with its accessor where it has one."""
        reference = cls.from_symbol(row).subject_reference()
        accessor = cls._accessor(row)
        if accessor:
            reference["accessor"] = accessor
        return reference

    @classmethod
    def _references_of(cls, control: Any, ids: set[Any]) -> dict[int, dict[str, Any]]:
        """The symbol rows of the ids given, by id (one read)."""
        wanted = sorted(one for one in ids if one is not None)
        if not wanted:
            return {}
        return {row["code_symbol_id"]: row for row in control.index_symbols(wanted)}

    @classmethod
    def _summary(cls, documentation: str | None, length: int) -> str | None:
        """The first line of a docstring, shortened with '...' where it is longer."""
        if not documentation or not documentation.strip():
            return None
        line = documentation.strip().split("\n", 1)[0]
        return line if len(line) <= length else f"{line[:length - 3]}..."

    @classmethod
    def member_item(cls, row: dict[str, Any]) -> dict[str, Any]:
        """One owned symbol as a member: its reference, kind, line and summary."""
        item = {"object": cls._reference_of(row), "kind": row["symbol_kind"],
                "name": row["name"], "line": row.get("start_line")}
        summary = cls._summary(row.get("docstring"), 160)
        if summary:
            item["summary"] = summary
        return item

    @classmethod
    def comment_item(cls, row: dict[str, Any]) -> dict[str, Any]:
        """One comment, with the name it belongs to where the index states one."""
        item = {"kind": "comment", "line": row.get("start_line"), "text": row["text"]}
        if row.get("associated_name"):
            item["about"] = row["associated_name"]
        return item

    # -- resolution ----------------------------------------------------------------------

    @classmethod
    def _resolve(cls, control: Any, reference: dict[str, Any]) -> dict[str, Any]:
        """The one subject a reference names; otherwise the answer saying why not."""
        kind = reference["kind"]
        if kind == CODE_SYMBOL:
            return cls._resolve_symbol(control, reference)
        if kind == CLASS_ATTRIBUTE:
            owner = cls._resolve_symbol(control, reference["owner"])
            if "status" in owner:
                return owner
            for row in control.index_class_attributes(owner["row"]["code_symbol_id"]):
                if row["name"] == reference["name"]:
                    return {**owner, "kind": kind, "attribute": row,
                            "reference": cls._attribute_reference(owner["reference"], row)}
            return cls._not_identified(reference["name"])
        if kind in ("code_file", "code_structure"):
            subject = IndexContainer.resolve(control, reference)
            return subject or cls._not_identified(
                reference.get("relative_path") or reference.get("node_id"))
        return cls._resolve_database(control, reference)

    @classmethod
    def _attribute_reference(cls, owner: dict[str, Any],
                             row: dict[str, Any]) -> dict[str, Any]:
        """A class attribute's reference: its owning class and its name."""
        return {"kind": CLASS_ATTRIBUTE, "owner": dict(owner), "name": row["name"]}

    @classmethod
    def _not_identified(cls, named: str) -> dict[str, Any]:
        """Nothing indexed matches: stated as a lead, never as absence."""
        return {"status": "not_identified", "named": named,
                "note": "The index holds no such object. This is not evidence of absence: "
                        "an unpublished nested definition, a new file or an unindexed "
                        "repository is not in it."}

    @classmethod
    def _resolve_symbol(cls, control: Any, reference: dict[str, Any]) -> dict[str, Any]:
        """The one published symbol of a repository, identity and accessor."""
        identity = reference["dotted_identity"]
        repository = reference["repository_key"]
        rows = [row for row in control.index_symbols_named(identity, True)
                if row["repository_key"] == repository and row["dotted_identity"] == identity]
        if reference.get("accessor"):
            rows = [row for row in rows if cls._accessor(row) == reference["accessor"]]
        if not rows:
            answer = cls._not_identified(identity)
            outer = identity.rpartition(".")[0]
            containing = [row for row in control.index_symbols_named(outer, True)
                          if row["repository_key"] == repository
                          and row["symbol_kind"] in ("function", "method")] if outer else []
            if containing:
                answer["contained_in"] = cls._reference_of(containing[0])
            return answer
        if len(rows) > 1:
            return {"status": "ambiguous", "total": len(rows), "candidates": [
                {"object": cls._reference_of(row), "path": row["relative_path"],
                 "line": row.get("start_line"), "kind": row["symbol_kind"],
                 "accessor": cls._accessor(row)}
                for row in rows[:cls._AMBIGUOUS_CANDIDATES]]}
        row = rows[0]
        return {"kind": CODE_SYMBOL, "row": row, "reference": cls._reference_of(row),
                "repository_key": row["repository_key"],
                "location": {"repository_key": row["repository_key"],
                             "path": row["relative_path"], **{key: row.get(key) for key in (
                                 "start_line", "start_column", "end_line", "end_column",
                                 "name_line", "name_column")}}}

    @classmethod
    def _resolve_database(cls, control: Any, reference: dict[str, Any]) -> dict[str, Any]:
        """The one database object, or member of one, a reference names."""
        member = reference["kind"] == "indexed_database_member"
        wanted = reference["owner"] if member else reference
        rows = IndexedDatabaseObject.matches(control, wanted)
        if not rows:
            return cls._not_identified(f"{wanted['schema']}.{wanted['name']}")
        if len(rows) > 1:
            return {"status": "ambiguous", "total": len(rows), "candidates": [
                {"object": {**IndexedDatabaseObject.from_row(row).subject_reference(),
                            "source": row["source_key"]}}
                for row in rows[:cls._AMBIGUOUS_CANDIDATES]]}
        row = rows[0]
        owner = IndexedDatabaseObject.from_row(row)
        subject = {"kind": reference["kind"], "row": row, "owner": owner,
                   "reference": owner.subject_reference(), "repository_key": None,
                   "location": {"source": row["source_key"]}}
        if not member:
            return subject
        for one in control.index_database_members(row["code_db_object_id"]):
            if (one["member_kind"], one["member_name"]) == (
                    reference["member_kind"], reference["name"]):
                subject["member"] = one
                subject["reference"] = owner.member_of(one).subject_reference()
                return subject
        return cls._not_identified(reference["name"])

    @classmethod
    def _published(cls, control: Any, repository_key: str | None) -> dict[str, Any] | None:
        """The published provenance of the subject's repository."""
        if not repository_key:
            return None
        row = control.published_repository(repository_key) or {}
        indexed = row.get("indexed_ts")
        return {"repository_key": repository_key, "revision": row.get("revision"),
                "working_tree_status": row.get("working_tree_status"),
                "indexed_ts": str(indexed) if indexed else None,
                "freshness": {"state": "unknown", "reason": "not observed by this read"}}

    # -- bounding ------------------------------------------------------------------------

    @classmethod
    def _length(cls, value: Any) -> int:
        """A value's length as it is sent."""
        return len(json.dumps(value, default=str))

    @classmethod
    def _bounded(cls, items: list[dict[str, Any]], offset: int, room: int,
                 capacity: int) -> tuple[list[dict[str, Any]], int]:
        """The items from the first that fit ``room``, and the room left. An item longer
        than ``capacity`` is replaced by its length and where to ask for it."""
        taken: list[dict[str, Any]] = []
        for position, item in enumerate(items):
            length = cls._length(item) + 2
            if length > capacity:
                item = {"omitted": True, "kind": item.get("kind"), "line": item.get("line"),
                        "length": length - 2,
                        "fragments": -(-(length - 2) // cls._FRAGMENT_CHARACTERS),
                        "offset": offset + position}
                length = cls._length(item) + 2
            if length > room:
                break
            taken.append(item)
            room -= length
        return taken, room

    @classmethod
    def _fragment(cls, items: list[dict[str, Any]], number: int) -> list[str]:
        """Piece ``number`` of the one item's JSON text; none past the last."""
        if not items:
            return []
        start = (number - 1) * cls._FRAGMENT_CHARACTERS
        piece = json.dumps(items[0], default=str)[start:start + cls._FRAGMENT_CHARACTERS]
        return [piece] if piece else []

    # -- sections (#3197) ----------------------------------------------------------------

    @classmethod
    def sections(cls, control: Any, request: dict[str, Any]) -> dict[str, Any]:
        """The requested sections of one indexed object (#3197), bounded. Only what a
        requested section states is read."""
        refused = cls._checked("sections", request)
        if refused:
            return refused
        subject = cls._resolve(control, request["object"])
        if "status" in subject:
            return subject
        names = list(request.get("sections", cls._DEFAULT_SECTIONS))
        answer: dict[str, Any] = {
            "status": "found", "object": subject["reference"],
            "location": subject["location"], "sections": {}, "coverage": [],
            "index": cls._published(control, subject["repository_key"])}
        gathered = {name: cls._section_items(control, subject, name)
                    for name in names if name != "coverage"}
        answer["coverage"] = cls._coverage(subject, gathered)
        capacity = cls._ANSWER_LIMIT - cls._length(answer) - 200 * len(gathered) - 200
        room = capacity
        limit = request.get("limit", cls._SECTION_LIMIT)
        offset = request.get("offset", 0)
        for name, (knowledge, items) in gathered.items():
            page = items[offset:offset + limit]
            following: int | None = None
            if "fragment" in request:
                taken: list[Any] = cls._fragment(page, request["fragment"])
            else:
                taken, room = cls._bounded(page, offset, room, capacity)
                if offset + len(taken) < len(items):
                    following = offset + len(taken)
            answer["sections"][name] = {"knowledge": knowledge, "total": len(items),
                                        "items": taken, "next_offset": following}
        return answer

    @classmethod
    def _coverage(cls, subject: dict[str, Any],
                  gathered: dict[str, tuple[str, list[dict[str, Any]]]]) -> list[str]:
        """What the index does not hold and where else to read, from what was already read."""
        coverage = [
            "Static index only: run-time values, dynamic dispatch and unpublished nested "
            "definitions are not in it.",
            "A section not asked for was not read; ask for it by name."]
        if subject["kind"] == CODE_SYMBOL:
            coverage.append(
                "Comments outside this object's lines are in the documentation section of its "
                f"code_file: repository_key {subject['repository_key']}, relative_path "
                f"{subject['location']['path']}.")
        steps = gathered.get("behaviour", ("", []))[1]
        headless = [one.get("line") for one in steps
                    if one.get("kind") == "loop" and one.get("text") in cls._HEADLESS_LOOPS]
        if headless:
            coverage.append(f"{len(headless)} loops have no indexed header, at lines "
                            f"{cls._lines(headless)} (#3203).")
        reasons = sorted({one["partial"] for one in steps if one.get("partial")})
        if reasons:
            bounds = [one.get("line") for one in steps if one.get("kind") == "boundary"]
            coverage.append(
                f"Control flow is partial here: {'; '.join(reasons)}. Boundary steps hold "
                "their source text only; their bodies are not broken down into steps "
                f"(#3236). Boundary lines: {cls._lines(bounds)}.")
        return coverage

    @classmethod
    def _lines(cls, lines: list[Any]) -> str:
        """Line numbers as text: the first twenty, then how many more."""
        stated = ", ".join(str(one) for one in lines[:20]) or "none"
        return f"{stated} and {len(lines) - 20} more" if len(lines) > 20 else stated

    @classmethod
    def _section_items(cls, control: Any, subject: dict[str, Any],
                       section: str) -> tuple[str, list[dict[str, Any]]]:
        """One section's knowledge and items, asked of the owner of the subject's kind."""
        kind = subject["kind"]
        if kind in ("code_file", "code_structure"):
            return IndexContainer.section_items(control, subject, section, False)
        if kind == "indexed_database_object":
            return subject["owner"].section_items(control, subject["row"], section)
        if kind != CODE_SYMBOL and section != "signature":
            return "unknown", []
        if kind == "indexed_database_member":
            return "present", [subject["owner"].member_facts(subject["member"])]
        if kind == CLASS_ATTRIBUTE:
            return "present", [cls._attribute_item(subject["reference"]["owner"],
                                                   subject["attribute"])]
        reader = {"signature": cls._signature_items,
                  "documentation": cls._documentation_items,
                  "members": cls._members_items, "behaviour": cls._behaviour_items,
                  "claims": cls._claims_items}[section]
        items = reader(control, subject)
        if items:
            return "present", items
        return ("unknown" if section == "claims" else "absent"), items

    @classmethod
    def _attribute_item(cls, owner: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
        """One class attribute with its reference and declared facts."""
        return {"object": cls._attribute_reference(owner, row), "kind": CLASS_ATTRIBUTE,
                "annotation": row.get("annotation"), "default": row.get("default_expression"),
                "has_default": row.get("has_default"), "ordinal": row.get("ordinal")}

    @classmethod
    def _signature_items(cls, control: Any,
                         subject: dict[str, Any]) -> list[dict[str, Any]]:
        """The declaration as written, then its parameters; for a class, its attributes."""
        row = subject["row"]
        head = {"kind": "declaration", "symbol_kind": row["symbol_kind"],
                "line": row.get("start_line"), "returns": row.get("returns_annotation"),
                "decorators": row.get("decorators"), "is_async": row.get("is_async"),
                "class_keywords": row.get("class_keywords")}
        if row["symbol_kind"] == "class":
            return [head, *[cls._attribute_item(subject["reference"], one) for one in
                            control.index_class_attributes(row["code_symbol_id"])]]
        return [head, *[
            {"kind": "parameter", "name": one["name"], "ordinal": one.get("ordinal"),
             "parameter_kind": one.get("parameter_kind"), "annotation": one.get("annotation"),
             "default": one.get("default_expression"), "has_default": one.get("has_default")}
            for one in control.index_parameters(row["code_symbol_id"])]]

    @classmethod
    def _documentation_items(cls, control: Any,
                             subject: dict[str, Any]) -> list[dict[str, Any]]:
        """Its docstring, its comments and what producers document its definition as."""
        row = subject["row"]
        items = [{"kind": "docstring", "text": row["docstring"]}] if row.get("docstring") else []
        items += [cls.comment_item(one) for one in control.index_comments(
            row["code_file_id"], row.get("start_line"), row.get("end_line"))]
        items += [{"kind": "producer_documentation", "producer": one["producer"],
                   "text": one["documentation"]}
                  for one in control.index_definition_documentation(row["code_symbol_id"])
                  if one.get("documentation")]
        return items

    @classmethod
    def _members_items(cls, control: Any, subject: dict[str, Any]) -> list[dict[str, Any]]:
        """The symbols it directly owns; for a class, its attributes as well."""
        row = subject["row"]
        items = [cls.member_item(one)
                 for one in control.index_members([row["code_symbol_id"]], None)]
        if row["symbol_kind"] == "class":
            items += [cls._attribute_item(subject["reference"], one) for one in
                      control.index_class_attributes(row["code_symbol_id"])]
        return items

    @classmethod
    def _behaviour_items(cls, control: Any,
                         subject: dict[str, Any]) -> list[dict[str, Any]]:
        """Its flow steps with where each leads, its return sites and its assignments."""
        identity = subject["row"]["code_symbol_id"]
        rows = control.object_map_flow_steps(identity)
        lines = {one["node_key"]: one.get("source_line") for one in rows}
        steps: dict[str, dict[str, Any]] = {}
        for one in rows:
            step = steps.get(one["node_key"])
            if step is None:
                step = steps[one["node_key"]] = {
                    "kind": one["kind"], "line": one.get("source_line"),
                    "end_line": one.get("end_line"), "text": one.get("text"), "next": []}
                if one.get("target_identity"):
                    step["target"] = one["target_identity"]
                if (one["kind"] in ("boundary", "entry")
                        and one.get("coverage_status") not in (None, "complete")):
                    step["partial"] = one.get("coverage_reason") or one["coverage_status"]
            if one.get("transition_kind"):
                step["next"].append({"on": one["transition_kind"],
                                     "line": lines.get(one.get("to_key"))})
        items = list(steps.values())
        items += [{"kind": "return_site", "line": one.get("source_line"),
                   "has_value": one.get("has_value"), "value_kind": one.get("value_kind"),
                   "value": one.get("value_chain")}
                  for one in control.index_return_sites(identity)]
        items += [{"kind": "assignment", "line": one.get("source_line"),
                   "column": one.get("source_column"), "target_kind": one.get("target_kind"),
                   "target": one.get("target_chain"), "attribute": one.get("attribute_name"),
                   "key": one.get("key"), "augmented": one.get("is_augmented")}
                  for one in control.index_assignments(identity)]
        return items

    @classmethod
    def _claims_items(cls, control: Any, subject: dict[str, Any]) -> list[dict[str, Any]]:
        """Its claims, active and retired, and the approved relationships of their object
        identities. Observed relationships are never among them."""
        claims = control.index_claim_history(subject["row"]["code_symbol_id"])
        if not claims:
            return []
        active: dict[int, dict[str, Any]] = {}
        if any(one.get("status") == "active" for one in claims):
            active = {one["canonical_object_id"]: one for one in control.object_map_claims()}
        items = []
        for one in claims:
            stated = active.get(one["canonical_object_id"], {})
            item = {"kind": "claim", **{key: one.get(key) for key in (
                "object_identity_id", "object_key", "responsibility", "status",
                "lifecycle_state", "evaluation_outcome", "evaluation_reason",
                "is_contradicted", "successor_status")}}
            item.update({key: stated[key] for key in (
                "authority", "public_seam", "must_not_bypass") if stated.get(key)})
            items.append(item)
        identities = sorted({one["object_identity_id"] for one in claims})
        related = control.index_approved_relationships(identities)
        others = cls._references_of(
            control, {one.get("other_code_symbol_id") for one in related})
        for one in related:
            item = {"kind": "approved_relationship",
                    "relationship": one["relationship_kind"],
                    "direction": "outgoing"
                    if one["source_object_identity_id"] in identities else "incoming",
                    "optional": one.get("is_optional"), "condition": one.get("condition"),
                    "other_object_key": one.get("other_object_key"),
                    "decision": one.get("decision_reference")}
            other = others.get(one.get("other_code_symbol_id"))
            if other:
                item["other"] = cls._reference_of(other)
            items.append(item)
        return items

    # -- references (#3196) ----------------------------------------------------------------

    @classmethod
    def references(cls, control: Any, request: dict[str, Any]) -> dict[str, Any]:
        """The incoming or outgoing references of one indexed object (#3196), bounded.
        A possible caller is listed apart and never as a caller."""
        refused = cls._checked("references", request)
        if refused:
            return refused
        subject = cls._resolve(control, request["object"])
        if "status" in subject:
            return subject
        answer: dict[str, Any] = {
            "status": "found", "object": subject["reference"],
            "direction": request["direction"], "complete": False, "why_incomplete": [],
            "index": cls._published(control, subject["repository_key"])}
        if subject["kind"].startswith("indexed_database"):
            return cls._database_references(control, subject, request, answer)
        if subject["kind"] == CLASS_ATTRIBUTE:
            return cls._attribute_references(control, subject, request, answer)
        return cls._code_references(control, subject, request, answer)

    @classmethod
    def _page(cls, answer: dict[str, Any], key: str, items: list[dict[str, Any]], total: int,
              request: dict[str, Any]) -> None:
        """Put one bounded page of ``items`` -- the rows from the request's offset -- under
        ``key``, with where the next one starts. An item the answer has no room for is
        stated by its length, so a page always advances."""
        offset = request.get("offset", 0)
        following: int | None = None
        if "fragment" in request:
            taken: list[Any] = cls._fragment(items, request["fragment"])
        else:
            room = cls._ANSWER_LIMIT - cls._length(answer) - 200
            taken, _ = cls._bounded(items, offset, room, room - 200)
            if offset + len(taken) < total:
                following = offset + len(taken)
        answer.setdefault(key, {}).update(items=taken, next_offset=following)

    @classmethod
    def _code_references(cls, control: Any, subject: dict[str, Any],
                         request: dict[str, Any],
                         answer: dict[str, Any]) -> dict[str, Any]:
        """References of a symbol, file, package or repository."""
        row = subject.get("row") or {}
        symbol = subject["kind"] == CODE_SYMBOL
        symbols = [row["code_symbol_id"]] if symbol else None
        files = None if symbol else [one["code_file_id"] for one in subject["files"]]
        incoming = request["direction"] == "incoming"
        tests = request.get("include_tests", False)
        asked = request.get("kinds") or None
        kinds = [one for one in asked if one in cls._EDGE_KINDS] if asked else list(
            cls._EDGE_KINDS)
        limit = request.get("limit", cls._REFERENCE_LIMIT)
        offset, part = request.get("offset", 0), request.get("part")
        answer["why_incomplete"] = [
            "Calls on receivers the index does not know are not resolved references.",
            "Dynamic dispatch, registration and string references are not proven."]
        if not symbol:
            answer["why_incomplete"].append(
                "Producer implementation relationships are read for a symbol, not for a "
                "file, package or repository: ask on the symbol.")
        if asked and not incoming and cls._BINDING_KIND not in asked:
            answer["why_incomplete"].append(
                "Procedure-map bindings are the kind 'binding', which 'kinds' did not ask for.")

        def counts(resolved: bool, possible: str | None, by_directory: bool = False,
                   take: int | None = None, skip: int = 0) -> list[dict[str, Any]]:
            """The file counts of one population."""
            return control.index_relationship_file_counts(
                symbols, files, possible, kinds, incoming, resolved, tests, by_directory,
                take, skip)

        others_held, hidden = cls._other_relationships(control, subject, request)
        extras = [item for item, _, _ in others_held]
        possible = row.get("name") if symbol and incoming else None
        # An unresolved reference names no target, so a container has none incoming.
        attributable = symbol or not incoming

        def left_out(resolved: bool, name: str | None) -> int:
            """The tests left out of one population, whichever page is asked."""
            return 0 if tests else cls._totals(counts(resolved, name, take=1), tests)[1]

        # excluded_tests is one figure for everything asked: every page and grouping.
        if request.get("group"):
            answer["excluded_tests"] = hidden + (
                left_out(False, possible) if attributable else 0)

            def objects(take: int, skip: int) -> list[dict[str, Any]]:
                """One page of the counts by the objects at both ends."""
                return control.index_relationship_object_counts(
                    symbols, files, kinds, incoming, tests, take, skip)

            if request["group"] == "object":
                rows = objects(limit, offset)
                first = rows or (objects(1, 0) if offset else [])
                total = int(first[0]["objects_total"]) if first else 0
                references = int(first[0]["relationships_total"]) if first else 0
                entries = cls._grouped_items(control, subject, rows)
                # The counts by object do not state the tests left out of them.
                answer["excluded_tests"] += left_out(True, None)
            else:
                rows = counts(True, None, take=limit, skip=offset)
                first = rows or (counts(True, None, take=1) if offset else [])
                total = int(first[0]["paths_total"]) if first else 0
                references, excluded = cls._totals(first, tests)
                answer["excluded_tests"] += excluded
                # A path holding only tests counts nothing without them: not an entry.
                entries = [one for one in (
                    cls._path_count(subject, each, tests) for each in rows) if one["count"]]
            # Producer relationships and bindings are one row per relationship: they follow
            # the counted entries, each stated as it is, with both of its ends.
            near = "to" if incoming else "from"
            start = max(0, offset - total)
            for item in extras[start:start + max(0, limit - len(entries))]:
                entry = {**item, "count": 1, "tests": int(item.get("test", False))}
                if symbol:
                    entry.setdefault(near, subject["reference"])
                entries.append(entry)
            answer["resolved"] = {"total": total + len(extras),
                                  "references_total": references + len(extras)}
            cls._page(answer, "resolved", entries, answer["resolved"]["total"], request)
            return answer

        population = counts(True, None)
        total, excluded = cls._totals(population, tests)
        answer["resolved"] = {"total": total + len(extras)}
        answer["excluded_tests"] = excluded + hidden

        unresolved: list[dict[str, Any]] = []
        if not attributable:
            answer["unresolved"] = {
                "total": 0, "production": 0,
                "meaning": "An unresolved reference names no target, so none can be "
                           "attributed to this object."}
        elif part == "unresolved" or (part is None and offset == 0):
            others = counts(False, possible)
            found, unresolved_tests = cls._totals(others, tests)
            production = found - (int(others[0]["tests_total"]) if tests and others else 0)
            answer["unresolved"] = {
                "total": found, "production": production,
                "meaning": "Calls to the same name whose receiver is not known: possible, "
                           "not confirmed." if incoming else
                           "Written references the index could not resolve."}
            answer["excluded_tests"] = excluded + hidden + unresolved_tests
            unresolved = control.index_relationships(
                symbols, files, possible, kinds, incoming, False, tests,
                limit if part == "unresolved" else cls._UNRESOLVED_ITEMS,
                offset if part == "unresolved" else 0)
        else:
            answer["excluded_tests"] += left_out(False, possible)

        resolved: list[dict[str, Any]] = []
        page_extras: list[dict[str, Any]] = []
        if part != "unresolved":
            resolved = control.index_relationships(
                symbols, files, None, kinds, incoming, True, tests, limit, offset)
            if len(resolved) < limit:
                start = max(0, offset - total)
                page_extras = extras[start:start + limit - len(resolved)]

        items = cls._relationship_items(control, subject, resolved + unresolved)

        if part != "unresolved" and offset == 0:
            answer["resolved"].update(cls._by_file(
                subject, population, tests,
                lambda: counts(True, None, by_directory=True),
                [(repository, path) for _, repository, path in others_held if path]))
        if part == "unresolved":
            answer["resolved"]["items"] = "not requested"
            cls._page(answer, "unresolved", items, answer["unresolved"]["total"], request)
            return answer
        if part is None and "unresolved" in answer:
            answer["unresolved"]["items"], _ = cls._bounded(
                items[len(resolved):], 0, cls._UNRESOLVED_CHARACTERS,
                cls._UNRESOLVED_CHARACTERS - 200)
        if offset:
            answer["note"] = "by_file and the unresolved list are on the first page."
        cls._page(answer, "resolved", items[:len(resolved)] + page_extras,
                  answer["resolved"]["total"], request)
        return answer

    @classmethod
    def _totals(cls, rows: list[dict[str, Any]], include_tests: bool) -> tuple[int, int]:
        """The relationships counted, and the tests left out of them."""
        if not rows:
            return 0, 0
        total, tests = int(rows[0]["relationships_total"]), int(rows[0]["tests_total"])
        return (total, 0) if include_tests else (total - tests, tests)

    @classmethod
    def _path_count(cls, subject: dict[str, Any], row: dict[str, Any],
                    include_tests: bool) -> dict[str, Any]:
        """One file's or directory's count, naming its repository where it is another."""
        count = int(row["relationship_count"])
        if not include_tests:
            count -= int(row["test_count"])
        item = {"path": row["path"], "count": count}
        if row["repository_key"] != subject["repository_key"]:
            item["repository_key"] = row["repository_key"]
        return item

    @classmethod
    def _by_file(cls, subject: dict[str, Any], rows: list[dict[str, Any]], include_tests: bool,
                 directories: Callable[[], list[dict[str, Any]]],
                 others: list[tuple[str, str]]) -> dict[str, Any]:
        """The counts by file; by directory where the files are too long to list. ``others``
        are the places of the producer relationships and bindings, counted with them."""

        def added(counted: list[dict[str, Any]],
                  places: list[tuple[str, str]]) -> list[dict[str, Any]]:
            """The counted entries with one more for each place."""
            by_place = {(one.get("repository_key", subject["repository_key"]), one["path"]): one
                        for one in counted}
            for repository, path in places:
                entry = by_place.get((repository, path))
                if entry is None:
                    entry = by_place[repository, path] = {"path": path, "count": 0}
                    if repository != subject["repository_key"]:
                        entry["repository_key"] = repository
                entry["count"] += 1
            return list(by_place.values())

        entries = added([one for one in
                         (cls._path_count(subject, row, include_tests) for row in rows)
                         if one["count"]], others)
        answer: dict[str, Any] = {"by_file": entries, "by_file_level": "file",
                                  "files_total": len(entries)}
        if cls._length(entries) <= cls._BY_FILE_CHARACTERS:
            return answer
        entries = sorted(
            added([one for one in (cls._path_count(subject, row, include_tests)
                                   for row in directories()) if one["count"]],
                  [(repository, path[:path.rfind("/") + 1]) for repository, path in others]),
            key=lambda one: -one["count"])
        kept, _ = cls._bounded(entries, 0, cls._BY_FILE_CHARACTERS, cls._BY_FILE_CHARACTERS)
        answer.update(by_file=kept, by_file_level="directory",
                      directories_left_out=len(entries) - len(kept),
                      files_note="Ask with group file for the files.")
        return answer

    @classmethod
    def _end(cls, symbols: dict[int, dict[str, Any]], symbol_id: int | None,
             repository_key: str | None, path: str | None) -> dict[str, Any] | None:
        """The reference of one end: its symbol, or the file where it has none."""
        if symbol_id in symbols:
            return cls._reference_of(symbols[symbol_id])
        if repository_key and path:
            return {"kind": "code_file", "repository_key": repository_key,
                    "relative_path": path}
        return None

    @classmethod
    def _relationship_items(cls, control: Any, subject: dict[str, Any],
                            rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """One item per relationship row: its ends, where it is written and how it is used.
        A symbol subject is not repeated as an end of its own references."""
        if not rows:
            return []
        own = subject["row"]["code_symbol_id"] if subject["kind"] == CODE_SYMBOL else None
        symbols = cls._references_of(control, {
            one for row in rows for one in
            (row.get("source_code_symbol_id"), row.get("target_code_symbol_id"))
            if own is None or one != own})
        edges = sorted({row["code_edge_id"] for row in rows if row.get("code_edge_id")})
        uses: dict[int, dict[str, Any]] = {}
        for one in control.index_edge_details(edges) if edges else []:
            use = uses.setdefault(one["code_edge_id"], {})
            if one.get("access_role"):
                use["access"] = one["access_role"]
            if one.get("is_augmented_write"):
                use["augmented"] = True
            if one.get("ordinal") is not None:
                use.setdefault("arguments", []).append(
                    {key: one[key] for key in ("keyword", "argument_form", "argument_kind",
                                               "expression") if one.get(key)})
        files = {one["code_file_id"] for one in subject.get("files", [])}
        items = []
        for row in rows:
            source_id = row.get("source_code_symbol_id")
            target_id = row.get("target_code_symbol_id")
            item: dict[str, Any] = {"kind": row["edge_kind"], "line": row.get("source_line"),
                                    "path": row.get("relative_path")}
            if own is None or source_id != own:
                item["from"] = cls._end(symbols, source_id, row.get("repository_key"),
                                        row.get("relative_path"))
            if row["is_resolved"] and (own is None or target_id != own):
                item["to"] = cls._end(symbols, target_id, row.get("target_repository_key"),
                                      row.get("target_relative_path"))
            if not row["is_resolved"]:
                item["to_reference"] = row.get("to_reference")
            # A target is published as a symbol or as a file; a symbol's file says where.
            target_file = row.get("target_code_file_id") or symbols.get(
                target_id, {}).get("code_file_id")
            if (own is not None and source_id == target_id == own) or (
                    row.get("code_file_id") in files and target_file in files):
                item["internal"] = True
            if row.get("is_test"):
                item["test"] = True
            item.update(uses.get(row.get("code_edge_id"), {}))
            items.append(item)
        return items

    @classmethod
    def _grouped_items(cls, control: Any, subject: dict[str, Any],
                       rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """One entry per kind and pair of objects, with its count and tests."""
        symbols = cls._references_of(control, {
            one for row in rows for one in
            (row.get("source_code_symbol_id"), row.get("target_code_symbol_id"))})
        inside = {(one["repository_key"], one["relative_path"])
                  for one in subject.get("files", [])}
        items = []
        for row in rows:
            source = cls._end(symbols, row.get("source_code_symbol_id"),
                              row.get("repository_key"), row.get("relative_path"))
            target = cls._end(symbols, row.get("target_code_symbol_id"),
                              row.get("target_repository_key"), row.get("target_relative_path"))
            internal = source == target or (
                (row.get("repository_key"), row.get("relative_path")) in inside and
                (row.get("target_repository_key"), row.get("target_relative_path")) in inside)
            items.append({"kind": row["edge_kind"], "from": source, "to": target,
                          "count": int(row["relationship_count"]),
                          "tests": int(row["test_count"]), "internal": internal})
        return items

    @classmethod
    def _other_relationships(
            cls, control: Any, subject: dict[str, Any], request: dict[str, Any],
    ) -> tuple[list[tuple[dict[str, Any], str | None, str | None]], int]:
        """The relationships that are not index edges -- procedure-map bindings and what
        producers state -- each with the repository and file it is written in, under the
        request's kinds and test exclusion; and how many tests that left out."""
        symbol = subject["kind"] == CODE_SYMBOL
        row = subject.get("row") or {}
        incoming = request["direction"] == "incoming"
        asked = request.get("kinds") or None
        own = row.get("code_symbol_id") if symbol else None
        bound: list[dict[str, Any]] = []
        if not incoming and (asked is None or cls._BINDING_KIND in asked):
            bound = control.index_database_bindings(
                [own] if symbol else None,
                None if symbol else [one["code_file_id"] for one in subject["files"]], None)
        produced: list[dict[str, Any]] = []
        if symbol and (asked is None or cls._PRODUCER_KIND in asked):
            produced = control.index_producer_relationships(own, incoming)
        symbols = cls._references_of(control, {
            *(one.get("code_symbol_id") for one in bound if one.get("code_symbol_id") != own),
            *(one.get("other_code_symbol_id") for one in produced)})

        held: list[tuple[dict[str, Any], str | None, str | None]] = []
        for one in bound:
            item: dict[str, Any] = {
                "kind": cls._BINDING_KIND, "line": one.get("source_line"),
                "path": one.get("relative_path"), "installation": one["installation"],
                "map": one["map_name"], "binding": one["binding_name"]}
            if one.get("code_db_object_id") is None:
                item["to_reference"] = f"{one.get('schema_name')}.{one.get('object_name')}"
            else:
                item["to"] = IndexedDatabaseObject.from_row(one).subject_reference()
            if own is None or one.get("code_symbol_id") != own:
                item["from"] = cls._end(symbols, one.get("code_symbol_id"),
                                        one.get("repository_key"), one.get("relative_path"))
            held.append((item, one.get("repository_key"), one.get("relative_path")))
        for one in produced:
            other = symbols.get(one.get("other_code_symbol_id"))
            end = "from" if incoming else "to"
            item = {"kind": cls._PRODUCER_KIND, "producer": one["producer"],
                    "symbol": one["other_symbol"], "resolution": one["resolution"],
                    **{flag: True for flag in ("is_reference", "is_implementation",
                                               "is_type_definition", "is_definition")
                       if one.get(flag)}}
            if other:
                item[end] = cls._reference_of(other)
            else:
                item[f"{end}_reference"] = one["other_symbol"]
            # It is written where its source is: the other end incoming, this one outgoing.
            written = other if incoming else row
            repository = written["repository_key"] if written else None
            path = written["relative_path"] if written else None
            if path:
                item["path"] = path
            held.append((item, repository, path))

        if not held:
            return held, 0
        tests = cls._test_files(control, {repository for _, repository, _ in held})
        for item, repository, path in held:
            if (repository, path) in tests:
                item["test"] = True
        if request.get("include_tests", False):
            return held, 0
        kept = [one for one in held if not one[0].get("test")]
        return kept, len(held) - len(kept)

    @classmethod
    def _test_files(cls, control: Any,
                    repositories: set[str | None]) -> set[tuple[str, str]]:
        """The files the index publishes as tests, in the repositories given."""
        return {(repository, one["relative_path"])
                for repository in repositories if repository
                for one in control.index_files(repository, "") if one.get("is_test")}

    @classmethod
    def _attribute_references(cls, control: Any, subject: dict[str, Any],
                              request: dict[str, Any],
                              answer: dict[str, Any]) -> dict[str, Any]:
        """The published occurrences of a class attribute."""
        answer["why_incomplete"] = [
            "Published occurrences only; reading and writing are not distinguished by the index."]
        if request["direction"] == "outgoing":
            answer["resolved"] = {"total": 0, "items": [], "next_offset": None}
            return answer
        rows = control.index_attribute_references(subject["attribute"]["code_class_attribute_id"])
        if not request.get("include_tests", False):
            answer["excluded_tests"] = sum(1 for one in rows if one["is_test"])
            rows = [one for one in rows if not one["is_test"]]
        if not rows:
            answer["why_incomplete"].append(
                "No published occurrence is not evidence that the attribute is unused.")
        offset = request.get("offset", 0)
        limit = request.get("limit", cls._REFERENCE_LIMIT)
        if request.get("group"):
            entries = cls._grouped_occurrences(control, subject, rows, request["group"])
            answer["resolved"] = {"total": len(entries), "references_total": len(rows)}
            cls._page(answer, "resolved", entries[offset:offset + limit], len(entries), request)
            return answer
        page = rows[offset:offset + limit]
        symbols = cls._references_of(control, {one.get("code_symbol_id") for one in page})
        items = [{"kind": cls._ATTRIBUTE_KIND, "line": one["source_line"],
                  "path": one["relative_path"], "access": "not distinguished by the index",
                  "from": cls._end(symbols, one.get("code_symbol_id"),
                                   one["repository_key"], one["relative_path"])}
                 for one in page]
        answer["resolved"] = {"total": len(rows)}
        cls._page(answer, "resolved", items, len(rows), request)
        return answer

    @classmethod
    def _grouped_occurrences(cls, control: Any, subject: dict[str, Any],
                             rows: list[dict[str, Any]], group: str) -> list[dict[str, Any]]:
        """Attribute occurrences counted by the file, or by the object, they are written in.
        A method counts as its class (SQ 4003 2.2)."""
        symbols = {} if group == "file" else cls._references_of(
            control, {one.get("code_symbol_id") for one in rows})
        classes = cls._references_of(control, {
            one.get("parent_code_symbol_id") for one in symbols.values()
            if one["symbol_kind"] == "method"})
        entries: dict[Any, dict[str, Any]] = {}
        for one in rows:
            if group == "file":
                key: Any = (one["repository_key"], one["relative_path"])
                entry = {"path": one["relative_path"], "count": 0}
                if one["repository_key"] != subject["repository_key"]:
                    entry["repository_key"] = one["repository_key"]
            else:
                found = symbols.get(one.get("code_symbol_id"))
                if found and found.get("parent_code_symbol_id") in classes:
                    found = classes[found["parent_code_symbol_id"]]
                source = cls._reference_of(found) if found else {
                    "kind": "code_file", "repository_key": one["repository_key"],
                    "relative_path": one["relative_path"]}
                key = tuple(sorted(source.items()))
                entry = {"kind": cls._ATTRIBUTE_KIND, "from": source,
                         "to": subject["reference"], "count": 0, "tests": 0,
                         "internal": False}
            held = entries.setdefault(key, entry)
            held["count"] += 1
            if "tests" in held and one["is_test"]:
                held["tests"] += 1
        return sorted(entries.values(), key=lambda one: -one["count"])

    @classmethod
    def _database_references(cls, control: Any, subject: dict[str, Any],
                             request: dict[str, Any],
                             answer: dict[str, Any]) -> dict[str, Any]:
        """References of a database object or one member, and the code that reaches it."""
        identity = subject["row"]["code_db_object_id"]
        owner: IndexedDatabaseObject = subject["owner"]
        member = subject.get("member", {}).get("code_db_member_id")
        incoming = request["direction"] == "incoming"
        limit = request.get("limit", cls._REFERENCE_LIMIT)
        offset = request.get("offset", 0)
        kinds = request.get("kinds") or None
        answer["why_incomplete"] = [
            "Indexed references only: dynamic SQL and unindexed databases are not in it."]
        # Bindings lead to an object, never to one of its members.
        reachable = incoming and member is None
        asked_bindings = not kinds or cls._BINDING_KIND in kinds
        if reachable and not asked_bindings:
            answer["why_incomplete"].append(
                "Procedure-map bindings are the kind 'binding', which 'kinds' did not ask for.")
        extras, hidden = (cls._reaching_code(control, subject, request)
                          if reachable and asked_bindings else ([], 0))
        if hidden:
            answer["excluded_tests"] = hidden
        if request.get("group"):
            total, references, items = cls._database_groups(control, subject, request)
            start = max(0, offset - total)
            items += [{**one, "count": 1}
                      for one in extras[start:start + max(0, limit - len(items))]]
            answer["resolved"] = {"total": total + len(extras),
                                  "references_total": references + len(extras)}
            cls._page(answer, "resolved", items, answer["resolved"]["total"], request)
            return answer
        if kinds and member is None:
            total, rows = cls._database_kind_page(control, identity, incoming, kinds,
                                                  limit, offset)
        elif kinds:
            every = [one for one in control.index_database_references(
                identity, member, incoming, None, 0) if one["reference_kind"] in kinds]
            total, rows = len(every), every[offset:offset + limit]
        else:
            rows = control.index_database_references(identity, member, incoming, limit, offset)
            first = rows or (control.index_database_references(
                identity, member, incoming, 1, 0) if offset else [])
            total = int(first[0]["references_total"]) if first else 0
        members: dict[int, dict[str, Any]] = {}
        if member is None and any(one.get("code_db_member_id") for one in rows):
            members = {one["code_db_member_id"]: owner.member_of(one).subject_reference()
                       for one in control.index_database_members(identity)}
        items = [owner.reference_item(
            one, incoming, subject["reference"] if member is not None
            else members.get(one.get("code_db_member_id"), subject["reference"]))
            for one in rows]
        answer["resolved"] = {"total": total + len(extras)}
        start = max(0, offset - total)
        items += extras[start:start + max(0, limit - len(items))]
        cls._page(answer, "resolved", items, answer["resolved"]["total"], request)
        return answer

    @classmethod
    def _database_groups(cls, control: Any, subject: dict[str, Any],
                         request: dict[str, Any]) -> tuple[int, int, list[dict[str, Any]]]:
        """One page of an object's or member's references counted by kind and other object,
        with the entries and references of the whole population asked for."""
        identity = subject["row"]["code_db_object_id"]
        member = subject.get("member", {}).get("code_db_member_id")
        incoming = request["direction"] == "incoming"
        limit = request.get("limit", cls._REFERENCE_LIMIT)
        offset = request.get("offset", 0)
        kinds = request.get("kinds") or None
        if member is not None or kinds:
            if member is None:
                counted = control.index_database_reference_counts(identity, incoming, None, 0)
            else:
                # The read of counts takes no member: the member's own rows are counted.
                held: dict[tuple[str, int], dict[str, Any]] = {}
                for one in control.index_database_references(
                        identity, member, incoming, None, 0):
                    held.setdefault((one["reference_kind"], one["code_db_object_id"]),
                                    {**one, "reference_count": 0})["reference_count"] += 1
                counted = list(held.values())
            # One row per kind and object, so the kind is filtered before the page is taken.
            every = [one for one in counted
                     if not kinds or one["reference_kind"] in kinds]
            total = len(every)
            references = sum(int(one["reference_count"]) for one in every)
            rows = every[offset:offset + limit]
        else:
            rows = control.index_database_reference_counts(identity, incoming, limit, offset)
            first = rows or (control.index_database_reference_counts(
                identity, incoming, 1, 0) if offset else [])
            total = int(first[0]["objects_total"]) if first else 0
            references = int(first[0]["references_total"]) if first else 0
        far, near = ("from", "to") if incoming else ("to", "from")
        return total, references, [
            {"kind": one["reference_kind"],
             far: IndexedDatabaseObject.from_row(one).subject_reference(),
             near: subject["reference"], "count": int(one["reference_count"]),
             "internal": one["code_db_object_id"] == identity} for one in rows]

    @classmethod
    def _database_kind_page(cls, control: Any, identity: int, incoming: bool,
                            kinds: list[str], limit: int,
                            offset: int) -> tuple[int, list[dict[str, Any]]]:
        """The total and one page of an object's references of some kinds. The read orders
        by kind, so each kind is one run whose place the counts state: only the page is
        transferred."""
        sizes: dict[str, int] = {}
        for one in control.index_database_reference_counts(identity, incoming, None, 0):
            kind = one["reference_kind"]
            sizes[kind] = sizes.get(kind, 0) + int(one["reference_count"])
        position, total, skip = 0, 0, offset
        rows: list[dict[str, Any]] = []
        for kind, size in sizes.items():
            if kind in kinds:
                total += size
                if skip >= size:
                    skip -= size
                elif len(rows) < limit:
                    rows += control.index_database_references(
                        identity, None, incoming, min(limit - len(rows), size - skip),
                        position + skip)
                    skip = 0
            position += size
        return total, rows

    @classmethod
    def _reaching_code(cls, control: Any, subject: dict[str, Any],
                       request: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        """The code reaching an object through a binding, directly or through a routine
        that references it; and how many tests the request left out."""
        identity = subject["row"]["code_db_object_id"]
        routines = control.index_database_reference_counts(identity, True, None, 0)
        reached = sorted({identity, *(
            one["code_db_object_id"] for one in routines
            if one["object_type"] in ("function", "procedure"))})
        bindings = control.index_database_bindings(None, None, reached)
        symbols = cls._references_of(control, {one.get("code_symbol_id") for one in bindings})
        items = []
        for one in bindings:
            item = {"kind": cls._BINDING_KIND, "installation": one["installation"],
                    "map": one["map_name"], "binding": one["binding_name"],
                    "line": one.get("source_line"), "path": one.get("relative_path")}
            source = cls._end(symbols, one.get("code_symbol_id"),
                              one.get("repository_key"), one.get("relative_path"))
            if source:
                item["from"] = source
            else:
                item["caller"] = "not indexed"
            item["to"] = subject["reference"]
            if one.get("code_db_object_id") != identity:
                item["through"] = IndexedDatabaseObject.from_row(one).subject_reference()
                item["to"] = item["through"]
            items.append(item)
        if not items:
            return items, 0
        tests = cls._test_files(control, {one.get("repository_key") for one in bindings})
        for item, one in zip(items, bindings, strict=True):
            if (one.get("repository_key"), one.get("relative_path")) in tests:
                item["test"] = True
        if request.get("include_tests", False):
            return items, 0
        kept = [item for item in items if not item.get("test")]
        return kept, len(items) - len(kept)

    # -- find (#3197) --------------------------------------------------------------------

    @classmethod
    def find(cls, control: Any, request: dict[str, Any]) -> dict[str, Any]:
        """The candidates for a name or a description (#3197): leads, never an owner."""
        refused = cls._checked("find", request)
        if refused:
            return refused
        answer: dict[str, Any] = {"status": "candidates"}
        if "name" in request:
            items = cls._named_candidates(control, request)
        else:
            found = control.search_index_objects(request["text"], cls._TEXT_CANDIDATES)
            items = cls._text_candidates(control, found)
            answer["search"] = {
                "considered": len(found), "limit": cls._TEXT_CANDIDATES,
                "cut": len(found) >= cls._TEXT_CANDIDATES, "filters_applied_after_cut": True}
        if request.get("repository_key"):
            items = [one for one in items if one["object"] and
                     one["object"].get("repository_key") == request["repository_key"]]
        if request.get("kinds"):
            items = [one for one in items if one.get("kind") in request["kinds"]]
        limit = request.get("limit", cls._FIND_LIMIT)
        offset = request.get("offset", 0)
        answer["total"] = len(items)
        answer["note"] = ("A candidate is a lead. No result is not evidence of absence."
                          + (" Text ranking is weak and does not search tests."
                             if "text" in request else ""))
        if not items:
            answer["status"] = "cut" if answer.get("search", {}).get("cut") else "none"
        room = cls._ANSWER_LIMIT - cls._length(answer) - 200
        taken, _ = cls._bounded(items[offset:offset + limit], offset, room, room)
        following = offset + len(taken)
        answer.update(items=taken, next_offset=following if following < len(items) else None)
        return answer

    @classmethod
    def _candidate(cls, row: dict[str, Any], matched_by: str) -> dict[str, Any]:
        """One published symbol as a candidate."""
        return {"object": cls._reference_of(row), "kind": row["symbol_kind"],
                "path": row["relative_path"],
                "lines": [row.get("start_line"), row.get("end_line")],
                "summary": cls._summary(row.get("docstring"), 200), "matched_by": matched_by}

    @classmethod
    def _named_candidates(cls, control: Any,
                          request: dict[str, Any]) -> list[dict[str, Any]]:
        """The symbols, files and database objects of one name, the closest match first."""
        name = request["name"]
        items = []
        for row in control.index_symbols_named(name, request.get("include_tests", False)):
            matched = "dotted_identity" if row["dotted_identity"] == name else (
                "qualified_name" if row["qualified_name"] == name else "name")
            items.append(cls._candidate(row, matched))
        for row in control.index_files(request.get("repository_key"), name):
            if row.get("is_test") and not request.get("include_tests", False):
                continue
            own = IndexContainer.of_file(row)
            items.append({"object": own.subject_reference(), "kind": "file",
                          "path": own.relative_path, "matched_by": "path",
                          "summary": cls._summary(row.get("module_docstring"), 200)})
        for row in control.index_database_objects(name):
            items.append({
                "object": IndexedDatabaseObject.from_row(row).subject_reference(),
                "kind": row["object_type"], "source": row["source_key"],
                "matched_by": "schema.name" if "." in name else "name"})
        order = ("dotted_identity", "qualified_name", "name", "path", "schema.name")
        return sorted(items, key=lambda one: order.index(one["matched_by"]))

    @classmethod
    def _text_candidates(cls, control: Any,
                         found: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The ranked search's candidates in its order, symbols read once by their ids."""
        symbols = cls._references_of(control, {one.get("code_symbol_id") for one in found})
        items, seen = [], set()
        for one in found:
            identity = one.get("code_symbol_id")
            if identity not in symbols:
                items.append({"object": None, "kind": one["kind"], "matched_by": "text",
                              "name": one["qualified_name"], "path": one.get("relative_path")})
            elif identity not in seen:
                seen.add(identity)
                items.append(cls._candidate(symbols[identity], "text"))
        return items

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
    #: A class attribute's owning class, as that class refers to itself (#3196).
    owner_reference: Mapping[str, Any] | None = field(default=None, compare=False)

    def subject_reference(self) -> dict[str, Any]:
        """A class attribute is its owning class and its name: the index publishes no
        dotted identity for one. Every other member is referred to as any object is."""
        if self.owner_reference is None:
            return super().subject_reference()
        # No identity is composed from the two names; the index resolves them.
        return {"kind": CLASS_ATTRIBUTE, "owner": dict(self.owner_reference),
                "name": self.name}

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
            owner_reference=owner.subject_reference(),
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
