"""Writing one snapshot into the relational code index.

The second destination for a ``CodeIndexSnapshot``. The committed JSONL is the
first, and both are written from the same value, so neither can describe a scan
the other did not see.

**The engine does not open a connection.** ``index`` is handed a
:class:`CodeIndexWriter` and knows nothing about providers, credentials or
installations; the application resolves one and passes it down. A library that
found its own database would make a scan impossible without one, and the
committed artifact has to stay reproducible from a bare checkout.

**Indexing replaces the whole index, it does not merge.** The estate is always
scanned as one snapshot, so a partial replacement would need someone to decide
which repositories are still current -- and that is the scan's answer, not a
caller's. A file deleted or renamed in the source therefore cannot survive.

**Atomicity belongs to the destination, not here.** One call hands over
everything, and what that call does with it -- a transaction, a promotion, a
file rewrite -- is the destination's business. This module never sequences a
wipe and a repopulate, because a caller that has to do that in order can be
interrupted between them.

Nothing here is authored. Every row is derived from a scan, which is what lets
a rebuild from source be the recovery path and lets the export prove the model.
"""

from __future__ import annotations

from typing import Any

from rey_lib.logs.app_logger import AppLogger
from rey_lib.repository_map.records import (
    RECORD_TYPE_ACCESS,
    RECORD_TYPE_ASSIGNMENT,
    RECORD_TYPE_CLASS_ATTRIBUTE,
    RECORD_TYPE_CALL_ARGUMENT,
    RECORD_TYPE_COMMENT,
    RECORD_TYPE_RAISE_SITE,
    RECORD_TYPE_RETURN_SITE,
    RECORD_TYPE_DEPENDENCY_EDGE,
    RECORD_TYPE_PARAMETER,
    RECORD_TYPE_FILE,
    RECORD_TYPE_SYMBOL,
    RECORD_TYPE_DEFINITION_EVIDENCE,
    RECORD_TYPE_EXTERNAL_SYMBOL_EVIDENCE,
    RECORD_TYPE_REFERENCE_EVIDENCE,
    RECORD_TYPE_SEMANTIC_COVERAGE,
    RECORD_TYPE_SYMBOL_RELATIONSHIP_EVIDENCE,
)
from rey_lib.repository_map.writer import RepositoryMap

__all__ = ["IndexedRepository"]

logger = AppLogger(__name__)


class IndexedRepository:
    """One repository's indexed state, as rows rather than records.

    The shape the destination receives: the header's own facts, and the files
    and symbols beneath it with symbols already grouped by the file that
    declares them. Doing the grouping here means a destination never re-derives
    the relationship, and two destinations cannot disagree about it.

    Attributes:
        repository: The repository key, which is the declared member name.
        header: The repository's observed state -- revision, branch, working
            tree status, hashes.
        files: One entry per file, each carrying its own symbol rows.
        raise_sites: One entry per raise written inside a declaration, owned
            the same way.
        call_arguments: One entry per argument written at a call, naming the
            call by position and callee and carrying the kind of edge that
            call was recorded as, which is how it resolves to exactly one.
        return_sites: One entry per return written inside a declaration, named
            by the declaration that contains it -- never by one enclosing that.
        class_attributes: One entry per name bound directly in a class body,
            naming its owning class the way parameters name their declaration.
        writes: One entry per syntactic write, and
        accesses: One entry per indexed access form, both naming their owning
            symbol the way parameters do.
        parameters: One entry per declared parameter, naming the symbol that
            declares it by name and position. Beside the files for the reason
            edges are: a parameter belongs to a declaration, and the promotion
            resolves that from the natural key rather than from storage ids.
        edges: One entry per proved reference, naming the file it was written
            in. Kept beside the files rather than under them: an edge is
            attributed to a file but is not a property of one, and grouping it
            underneath would suggest the extractor resolved an owner it did
            not.
        semantic_coverage: One entry per semantic producer: whether it ran,
            failed or does not apply to this repository (backlog 872).
        definition_evidence: A producer's definitions of declarations this
            repository records, carrying the symbol identity's fields.
        reference_evidence: A producer's symbol for every reference occurrence
            it emits (#1968 A6). Publication correlates it with definition
            evidence from every repository and resolves to ids.
        symbol_relationship_evidence: Every relationship a producer states,
            from a recorded definition or from one of its external symbols
            (#1968 A2); an external source carries no file.
        external_symbol_evidence: The symbols a producer describes without
            this repository defining them (#1968 A3). Owned by the repository.
    """

    __slots__ = ("repository", "header", "files", "edges", "parameters",
                 "writes", "accesses", "class_attributes", "return_sites",
                 "raise_sites", "call_arguments", "semantic_coverage",
                 "definition_evidence", "reference_evidence", "control_flow_nodes",
                 "control_flow_edges", "control_flow_coverage", "comments",
                 "symbol_relationship_evidence", "external_symbol_evidence")

    def __init__(
        self,
        repository: str,
        header: dict[str, Any],
        files: list[dict[str, Any]],
        edges: list[dict[str, Any]] | None = None,
        parameters: list[dict[str, Any]] | None = None,
        writes: list[dict[str, Any]] | None = None,
        accesses: list[dict[str, Any]] | None = None,
        class_attributes: list[dict[str, Any]] | None = None,
        return_sites: list[dict[str, Any]] | None = None,
        raise_sites: list[dict[str, Any]] | None = None,
        call_arguments: list[dict[str, Any]] | None = None,
        semantic_coverage: list[dict[str, Any]] | None = None,
        definition_evidence: list[dict[str, Any]] | None = None,
        reference_evidence: list[dict[str, Any]] | None = None,
        control_flow_nodes: list[dict[str, Any]] | None = None,
        control_flow_edges: list[dict[str, Any]] | None = None,
        control_flow_coverage: list[dict[str, Any]] | None = None,
        comments: list[dict[str, Any]] | None = None,
        symbol_relationship_evidence: list[dict[str, Any]] | None = None,
        external_symbol_evidence: list[dict[str, Any]] | None = None,
    ) -> None:
        self.symbol_relationship_evidence = (
            symbol_relationship_evidence if symbol_relationship_evidence is not None else []
        )
        self.external_symbol_evidence = (
            external_symbol_evidence if external_symbol_evidence is not None else []
        )
        self.comments = comments if comments is not None else []
        self.control_flow_nodes = control_flow_nodes or []
        self.control_flow_edges = control_flow_edges or []
        self.control_flow_coverage = control_flow_coverage or []
        self.repository = repository
        self.header = header
        self.files = files
        self.edges = edges if edges is not None else []
        self.parameters = parameters if parameters is not None else []
        self.writes = writes if writes is not None else []
        self.accesses = accesses if accesses is not None else []
        self.class_attributes = (
            class_attributes if class_attributes is not None else []
        )
        self.return_sites = return_sites if return_sites is not None else []
        self.raise_sites = raise_sites if raise_sites is not None else []
        self.call_arguments = (
            call_arguments if call_arguments is not None else []
        )
        self.semantic_coverage = semantic_coverage if semantic_coverage is not None else []
        self.definition_evidence = (
            definition_evidence if definition_evidence is not None else []
        )
        self.reference_evidence = reference_evidence if reference_evidence is not None else []




#: The fields each owned fact carries into its staging row, beside the
#: repository and path. Named rather than derived from a record, so a field
#: added to one side without the other fails at the insert instead of being
#: silently dropped -- the defect end_column suffered.
_ASSIGNMENT_FIELDS = (
    "owner_qualified_name", "owner_line", "owner_column", "source_line",
    "source_column", "target_kind", "target_chain", "attribute_name", "key",
    "is_augmented",
)
_CLASS_ATTRIBUTE_FIELDS = (
    "owner_qualified_name", "owner_line", "owner_column", "name", "ordinal",
    "declaration_form", "is_annotated", "has_default", "is_optional",
    "annotation", "modifiers", "default_expression",
)
_COMMENT_FIELDS = (
    "start_line", "start_column", "end_line", "end_column", "text", "comment_form",
    "associated_kind", "associated_line", "associated_column", "associated_name",
)
_RETURN_SITE_FIELDS = (
    "owner_qualified_name", "owner_line", "owner_column", "source_line",
    "source_column", "ordinal", "has_value", "value_kind", "value_chain",
)
_RAISE_SITE_FIELDS = (
    "owner_qualified_name", "owner_line", "owner_column", "source_line",
    "source_column", "ordinal", "is_bare", "value_kind", "value_chain",
    "callee_chain", "has_cause",
)
_CALL_ARGUMENT_FIELDS = (
    "source_line", "source_column", "callee", "edge_kind", "ordinal",
    "argument_form", "keyword", "argument_kind", "literal_argument",
    "expression",
)
_DEFINITION_EVIDENCE_FIELDS = (
    "qualified_name", "name_line", "name_column", "symbol", "producer", "documentation",
)
_REFERENCE_EVIDENCE_FIELDS = (
    "end_line", "end_column", "symbol", "occurrence_kind", "package",
    "is_standard_library", "producer", "start_line", "start_column", "symbol_roles",
)
_SEMANTIC_COVERAGE_FIELDS = (
    "producer", "producer_version", "status", "reason", "position_encoding",
    "documents", "occurrences", "refused_occurrences", "duplicate_occurrences",
    "duplicate_relationships", "duplicate_external_symbols", "refused_external_symbols",
    "out_of_scope_documents",
)
_SYMBOL_RELATIONSHIP_EVIDENCE_FIELDS = (
    "source_symbol", "symbol",
    "is_reference", "is_implementation", "is_type_definition", "is_definition", "producer",
    "source_producer_run", "source_description_digest",
)
_EXTERNAL_SYMBOL_EVIDENCE_FIELDS = (
    "symbol", "package", "kind", "display_name", "documentation",
    "signature_documentation", "enclosing_symbol", "producer",
    "producer_run", "description_digest",
)
_ACCESS_FIELDS = (
    "owner_qualified_name", "owner_line", "owner_column", "source_line",
    "source_column", "access_kind", "object_chain", "attribute_name",
    "method_name", "argument_present", "argument_kind", "literal_argument",
)


def _owned_rows(
    repository: str,
    repository_map: RepositoryMap,
    files: dict[str, dict[str, Any]],
    record_type: str,
    fields: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Return one record type as destination rows, dropping orphans loudly.

    Args:
        repository: The declared member name.
        repository_map: The map this scan produced.
        files: The inventory, keyed by path.
        record_type: Which records to project.
        fields: The fields each row carries.

    Returns:
        One row per record whose file the inventory carries.
    """
    rows: list[dict[str, Any]] = []
    for record in repository_map.records:
        if record["record_type"] != record_type:
            continue
        if record["source_path"] not in files:
            logger.warning(
                "%s: %s at %s:%s names a file the inventory does not carry",
                repository, record_type, record["source_path"],
                record.get("source_line", record.get("owner_line")),
            )
            continue
        rows.append({
            "relative_path": record["source_path"],
            **{field: record[field] for field in fields},
        })
    return rows


def _indexed(repository: str, repository_map: RepositoryMap) -> IndexedRepository:
    """Return one map as the rows a destination receives.

    A symbol names the file it is declared in by ``source_path``, and the
    inventory already holds that file, so grouping is a lookup rather than a
    join. A symbol naming a path the inventory does not carry is a generator
    defect: it is reported rather than written under an invented file.

    Args:
        repository: The declared member name.
        repository_map: The map this scan produced for it.

    Returns:
        The repository's whole indexed state.
    """
    files: dict[str, dict[str, Any]] = {}
    for record in repository_map.records:
        if record["record_type"] != RECORD_TYPE_FILE:
            continue
        classification = record["classification"]
        files[record["path"]] = {
            "relative_path": record["path"],
            "language": record["language"],
            "content_hash": record["content_hash"],
            "is_generated": classification["generated"],
            "is_vendor": classification["vendor"],
            "is_test": classification["test"],
            "module_docstring": record["module_docstring"],
            "symbols": [],
        }

    for record in repository_map.records:
        if record["record_type"] != RECORD_TYPE_SYMBOL:
            continue
        declared_in = files.get(record["source_path"])
        if declared_in is None:
            logger.warning(
                "%s: symbol %s names file %s, which the inventory does not carry",
                repository,
                record["qualified_name"],
                record["source_path"],
            )
            continue
        declared_in["symbols"].append(
            {
                "symbol_kind": record["symbol_kind"],
                "name": record["name"],
                "qualified_name": record["qualified_name"],
                "owner": record["owner"],
                "is_public": record["exported"],
                "start_line": record["source_line"],
                "start_column": record["source_column"],
                "end_line": record["end_line"],
                "end_column": record["end_column"],
                "returns_annotation": record["returns_annotation"],
                "dotted_identity": record["dotted_identity"],
                "is_generator": record["is_generator"],
                "name_line": record["name_line"],
                "name_column": record["name_column"],
                "docstring": record["docstring"],
                "is_async": record["is_async"],
                "decorators": record["decorators"],
                "class_keywords": record["class_keywords"],
            }
        )

    edges: list[dict[str, Any]] = []
    for record in repository_map.records:
        if record["record_type"] != RECORD_TYPE_DEPENDENCY_EDGE:
            continue
        if record["source_path"] not in files:
            logger.warning(
                "%s: edge at %s:%s names a file the inventory does not carry",
                repository,
                record["source_path"],
                record.get("source_line", record.get("owner_line")),
            )
            continue
        edges.append(
            {
                "relative_path": record["source_path"],
                "source_line": record["source_line"],
                "source_column": record["source_column"],
                "from_id": record["from"],
                "from_symbol": record["from_symbol"],
                "from_symbol_line": record["from_symbol_line"],
                "from_symbol_column": record["from_symbol_column"],
                "to_reference": record["to"],
                "edge_kind": record["edge_kind"],
                "evidence": record["evidence"],
                "end_line": record["end_line"],
                "end_column": record["end_column"],
                "access_role": record["access_role"],
                "is_augmented_write": record["is_augmented_write"],
            }
        )

    parameters: list[dict[str, Any]] = []
    for record in repository_map.records:
        if record["record_type"] != RECORD_TYPE_PARAMETER:
            continue
        if record["source_path"] not in files:
            logger.warning(
                "%s: parameter %s names a file the inventory does not carry",
                repository,
                record["owner_qualified_name"],
            )
            continue
        parameters.append(
            {
                "relative_path": record["source_path"],
                "owner_qualified_name": record["owner_qualified_name"],
                "owner_line": record["owner_line"],
                "owner_column": record["owner_column"],
                "name": record["name"],
                "ordinal": record["ordinal"],
                "parameter_kind": record["parameter_kind"],
                "has_default": record["has_default"],
                "is_optional": record["is_optional"],
                "annotation": record["annotation"],
                "default_expression": record["default_expression"],
            }
        )

    header = repository_map.header
    return IndexedRepository(
        repository=repository,
        header={
            "repository_key": header["repository"],
            "revision": header["head_commit"],
            "branch": header["branch"],
            "working_tree_status": header["working_tree_status"],
            "content_hash": header["content_hash"],
            "generator_version": header["generator_version"],
            "rules_hash": header["rules_hash"],
            # The source scope the index was made for (A7); None where the map does not
            # state it -- unrecorded, never the whole repository.
            "source_scope": header.get("source_scope"),
        },
        files=list(files.values()),
        edges=edges,
        parameters=parameters,
        writes=_owned_rows(repository, repository_map, files,
                           RECORD_TYPE_ASSIGNMENT, _ASSIGNMENT_FIELDS),
        accesses=_owned_rows(repository, repository_map, files,
                             RECORD_TYPE_ACCESS, _ACCESS_FIELDS),
        class_attributes=_owned_rows(
            repository, repository_map, files,
            RECORD_TYPE_CLASS_ATTRIBUTE, _CLASS_ATTRIBUTE_FIELDS,
        ),
        return_sites=_owned_rows(
            repository, repository_map, files,
            RECORD_TYPE_RETURN_SITE, _RETURN_SITE_FIELDS,
        ),
        raise_sites=_owned_rows(
            repository, repository_map, files,
            RECORD_TYPE_RAISE_SITE, _RAISE_SITE_FIELDS,
        ),
        call_arguments=_owned_rows(
            repository, repository_map, files,
            RECORD_TYPE_CALL_ARGUMENT, _CALL_ARGUMENT_FIELDS,
        ),
        comments=_owned_rows(
            repository, repository_map, files,
            RECORD_TYPE_COMMENT, _COMMENT_FIELDS,
        ),
        control_flow_nodes=_owned_rows(repository, repository_map, files, "control_flow_node",
            ("owner_qualified_name", "owner_line", "owner_column", "node_key", "kind", "source_line", "source_column", "end_line", "end_column",
             "text", "callee", "call_edge_kind", "commands")),
        control_flow_edges=_owned_rows(repository, repository_map, files, "control_flow_edge",
            ("owner_qualified_name", "owner_line", "owner_column", "from_key", "to_key", "kind")),
        control_flow_coverage=_owned_rows(repository, repository_map, files, "control_flow_coverage",
            ("owner_qualified_name", "owner_line", "owner_column", "status", "reason", "producer_version")),
        # Coverage belongs to the repository, not to a file.
        semantic_coverage=[
            {field: record[field] for field in _SEMANTIC_COVERAGE_FIELDS}
            for record in repository_map.records
            if record["record_type"] == RECORD_TYPE_SEMANTIC_COVERAGE
        ],
        definition_evidence=_owned_rows(
            repository, repository_map, files,
            RECORD_TYPE_DEFINITION_EVIDENCE, _DEFINITION_EVIDENCE_FIELDS,
        ),
        reference_evidence=_owned_rows(
            repository, repository_map, files,
            RECORD_TYPE_REFERENCE_EVIDENCE, _REFERENCE_EVIDENCE_FIELDS,
        ),
        # Every relationship the producer stated, none dropped here (#1968 A2):
        # a document's is owned by that document, which the reader only takes
        # from the inventory, and an external symbol's carries no file.
        symbol_relationship_evidence=[
            {
                "relative_path": record["source_path"],
                **{field: record[field] for field in _SYMBOL_RELATIONSHIP_EVIDENCE_FIELDS},
            }
            for record in repository_map.records
            if record["record_type"] == RECORD_TYPE_SYMBOL_RELATIONSHIP_EVIDENCE
        ],
        # An external symbol belongs to the repository, not to a file (#1968 A3).
        external_symbol_evidence=[
            {field: record[field] for field in _EXTERNAL_SYMBOL_EVIDENCE_FIELDS}
            for record in repository_map.records
            if record["record_type"] == RECORD_TYPE_EXTERNAL_SYMBOL_EVIDENCE
        ],
    )
