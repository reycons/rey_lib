"""The generated record-emitter registry.

Contract: rey_system_repository_map_correction.sgc.yaml (COR-009).

An emitter owns two things: how its records are acquired, and the key that
orders them deterministically. Adding a record type is that implementation plus
one entry in ``RECORD_EMITTERS``.

Acquisition is shared through ``ScanContext`` because the facts depend on each
other — reachability needs a graph, the graph needs registrations and globals,
violations need almost everything. Each stage is computed once, on demand, so
an emitter asks for what it needs without any emitter, or the writer, owning
the order those stages run in.

The writer keeps the header, the stream ordering contract, the content hash and
the atomic write. It holds no per-record-type sequence.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from rey_lib.repository_map.boundaries import check_architecture_boundaries
from rey_lib.repository_map.dispatchers import inventory_dispatchers_and_switches
from rey_lib.repository_map.entry_points import extract_runtime_entry_points
from rey_lib.repository_map.extractors import (
    extract_call_arguments,
    extract_comments,
    extract_class_attributes,
    extract_raise_sites,
    extract_return_sites,
    extract_declared_parameters,
    extract_writes_and_accesses,
    LANGUAGE_EXTRACTORS,
    extract_executable_references,
    extract_symbols,
)
from rey_lib.repository_map.globals_scan import extract_global_publications_and_consumers
from rey_lib.repository_map.graph import build_dependency_graph, compute_reachability
from rey_lib.repository_map.inventory import inventory_files
from rey_lib.repository_map.records import attributed_edges
from rey_lib.repository_map.records import ScanRules
from rey_lib.repository_map.registrations import extract_registrations
from rey_lib.repository_map.semantic_index import SemanticEvidence, semantic_evidence

__all__ = ["RECORD_EMITTERS", "RecordEmitter", "ScanContext"]


def _by_record_id(record: dict[str, Any]) -> Any:
    """Return the default ordering key: a record's own identity."""
    return record["record_id"]


@dataclass(frozen=True)
class RecordEmitter:
    """One generated record type, and how to acquire and order it.

    Attributes:
        record_type: The record_type this emitter produces.
        acquire: Returns the records from a scan context.
        order_by: Deterministic ordering key within this emitter's group.
    """

    record_type: str
    acquire: Callable[["ScanContext"], list[dict[str, Any]]]
    order_by: Callable[[dict[str, Any]], Any] = _by_record_id


class ScanContext:
    """One repository's analysis, computed once and shared between emitters.

    Each stage is a cached property, so the dependency order between stages is
    expressed by what they ask for rather than by a sequence someone maintains.

    Attributes:
        repo_root: Repository being scanned.
        rules: That repository's scan rules.
        publication_roots: Every repository checkout in the same publication.
        scope: The repository-relative paths the Codebase owns.
        repository: The Codebase's stable key, or None outside one.
    """

    def __init__(
        self, repo_root: Path, rules: ScanRules, publication_roots: tuple[Path, ...] = (),
        scope: tuple[str, ...] = (), repository: str | None = None,
    ) -> None:
        """Initialize the context.

        Args:
            repo_root: Repository being scanned.
            rules: That repository's scan rules.
            publication_roots: Every repository checkout in the same
                publication; empty outside one.
            scope: The repository-relative paths a Codebase owns (#2036); empty is
                the whole repository. Every emitter reads :attr:`files`, so the
                scope applies to every fact acquired here.
            repository: The Codebase's stable key (#2036). A semantic producer
                names a project that declares no distribution by it (#3051).
        """
        self.repo_root = repo_root
        self.rules = rules
        self.publication_roots = publication_roots
        self.scope = scope
        self.repository = repository

    @cached_property
    def files(self) -> list[Any]:
        """Return the inventoried files, within the scope."""
        return inventory_files(self.repo_root, self.rules, self.scope)

    @cached_property
    def _extraction(self) -> tuple[
        list[Any], list[dict[str, Any]], list[dict[str, Any]],
        list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]],
        list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]],
        list[dict[str, Any]], dict[str, str | None], list[dict[str, Any]],
    ]:
        """Return references, symbols, edges and parameters from one pass.

        Symbols and references come from the same parse of the same file, so
        they are acquired together rather than parsing twice.
        """
        references: list[Any] = []
        symbols: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        parameters: list[dict[str, Any]] = []
        writes: list[dict[str, Any]] = []
        accesses: list[dict[str, Any]] = []
        class_attributes: list[dict[str, Any]] = []
        return_sites: list[dict[str, Any]] = []
        raise_sites: list[dict[str, Any]] = []
        call_arguments: list[dict[str, Any]] = []
        module_docstrings: dict[str, str | None] = {}
        comments: list[dict[str, Any]] = []
        for file_record in self.files:
            if file_record.language not in LANGUAGE_EXTRACTORS:
                continue
            if not self.rules.extracts_facts_from(file_record):
                continue
            path = self.repo_root / file_record.path
            inventory = extract_symbols(path, file_record.language, file_record.path)
            file_references = extract_executable_references(
                path, file_record.language, file_record.path
            )
            # Both facts are in hand here, for every language, which is why
            # attribution happens once at this point rather than inside each
            # extractor. The extractors prove positions; this places one inside
            # another, and neither has to know how the other does it.
            file_references = attributed_edges(inventory.symbols, file_references)
            references.extend(file_references)
            symbols.extend(inventory.to_records())
            module_docstrings[file_record.path] = inventory.module_docstring
            comments.extend(
                record.to_dict() for record in extract_comments(
                    path, file_record.language, file_record.path
                )
            )
            edges.extend(edge.to_dict() for edge in file_references)
            parameters.extend(
                parameter.to_dict() for parameter in extract_declared_parameters(
                    path, file_record.language, file_record.path
                )
            )
            file_writes, file_accesses = extract_writes_and_accesses(
                path, file_record.language, file_record.path
            )
            writes.extend(record.to_dict() for record in file_writes)
            accesses.extend(record.to_dict() for record in file_accesses)
            class_attributes.extend(
                record.to_dict() for record in extract_class_attributes(
                    path, file_record.language, file_record.path
                )
            )
            return_sites.extend(
                record.to_dict() for record in extract_return_sites(
                    path, file_record.language, file_record.path
                )
            )
            raise_sites.extend(
                record.to_dict() for record in extract_raise_sites(
                    path, file_record.language, file_record.path
                )
            )
            call_arguments.extend(
                record.to_dict() for record in extract_call_arguments(
                    path, file_record.language, file_record.path
                )
            )
        return (references, symbols, edges, parameters, writes, accesses,
                class_attributes, return_sites, raise_sites, call_arguments,
                module_docstrings, comments)

    @cached_property
    def file_records(self) -> list[dict[str, Any]]:
        """Return each file's record, carrying the module docstring it was parsed for."""
        docstrings = self._extraction[10]
        return [
            {**record.to_dict(), "module_docstring": docstrings.get(record.path)}
            for record in self.files
        ]

    @cached_property
    def control_flow(self) -> list[dict[str, Any]]:
        """Flow evidence from each language's existing syntax owner."""
        records = []
        for file in self.files:
            extractor = LANGUAGE_EXTRACTORS.get(file.language)
            if extractor is not None and self.rules.extracts_facts_from(file):
                records.extend(record.to_dict() for record in extractor.control_flow(
                    self.repo_root / file.path, file.language, file.path))
        return records

    @property
    def references(self) -> list[Any]:
        """Return the executable reference edges."""
        return self._extraction[0]

    @cached_property
    def registrations(self) -> list[Any]:
        """Return the explicit id-to-object registrations."""
        return extract_registrations(self.repo_root, self.files, self.rules)

    @cached_property
    def entry_points(self) -> list[Any]:
        """Return the runtime entry points."""
        return extract_runtime_entry_points(self.repo_root, self.files, self.rules)

    @cached_property
    def global_report(self) -> Any:
        """Return the global publications and consumers."""
        return extract_global_publications_and_consumers(self.repo_root, self.files, self.rules)

    @cached_property
    def graph(self) -> Any:
        """Return the dependency graph."""
        return build_dependency_graph(
            self.files,
            self.references,
            self.registrations,
            self.entry_points,
            list(self.global_report.publications),
            list(self.global_report.consumers),
            self.rules,
        )

    @cached_property
    def reachability(self) -> list[Any]:
        """Return the reachability verdicts."""
        return compute_reachability(self.graph, self.files)

    @cached_property
    def dispatchers(self) -> list[Any]:
        """Return the dispatcher facts."""
        return inventory_dispatchers_and_switches(
            self.repo_root, self.files, self.rules, self.references
        )

    @cached_property
    def semantic(self) -> SemanticEvidence:
        """Return the semantic producers' evidence about this Codebase's files.

        The producers see exactly the inventoried files in scope, and run for the
        Codebase's scope under its key (#3051).
        """
        return semantic_evidence(
            self.repo_root,
            {file_record.path: file_record.language for file_record in self.files},
            self.publication_roots,
            scope=self.scope,
            codebase_key=self.repository,
        )

    @cached_property
    def violations(self) -> list[Any]:
        """Return the architecture violations.

        Guards run during generation through the same authority every consumer
        calls, so the map carries the verdicts its own evidence supports.
        """
        return check_architecture_boundaries(
            self.rules,
            references=self.references,
            publications=list(self.global_report.publications),
            files=self.files,
            entry_points=self.entry_points,
            dispatchers=self.dispatchers,
            registrations=self.registrations,
        )


# The registry. Order here is the stream's record-type order; within a group,
# each emitter's own key applies. Adding a record type is one entry plus its
# acquisition, and no central sequence changes.
RECORD_EMITTERS: tuple[RecordEmitter, ...] = (
    RecordEmitter("file", lambda ctx: ctx.file_records),
    RecordEmitter("symbol", lambda ctx: list(ctx._extraction[1])),
    RecordEmitter("dependency_edge", lambda ctx: list(ctx._extraction[2])),
    RecordEmitter("parameter", lambda ctx: list(ctx._extraction[3])),
    RecordEmitter("assignment", lambda ctx: list(ctx._extraction[4])),
    RecordEmitter("access", lambda ctx: list(ctx._extraction[5])),
    RecordEmitter("class_attribute", lambda ctx: list(ctx._extraction[6])),
    RecordEmitter("return_site", lambda ctx: list(ctx._extraction[7])),
    RecordEmitter("raise_site", lambda ctx: list(ctx._extraction[8])),
    RecordEmitter("call_argument", lambda ctx: list(ctx._extraction[9])),
    RecordEmitter("comment", lambda ctx: list(ctx._extraction[11])),
    *(RecordEmitter(kind, lambda ctx, kind=kind: [r for r in ctx.control_flow
                                                 if r["record_type"] == kind])
      for kind in ("control_flow_node", "control_flow_edge", "control_flow_coverage")),
    RecordEmitter("registration", lambda ctx: [r.to_dict() for r in ctx.registrations]),
    RecordEmitter("entry_point", lambda ctx: [r.to_dict() for r in ctx.entry_points]),
    RecordEmitter(
        "global_publication",
        lambda ctx: [r.to_dict() for r in ctx.global_report.publications],
    ),
    RecordEmitter(
        "global_consumer",
        lambda ctx: [r.to_dict() for r in ctx.global_report.consumers],
    ),
    RecordEmitter("reachability", lambda ctx: [r.to_dict() for r in ctx.reachability]),
    RecordEmitter("dispatcher", lambda ctx: [r.to_dict() for r in ctx.dispatchers]),
    RecordEmitter("architecture_violation", lambda ctx: [r.to_dict() for r in ctx.violations]),
    RecordEmitter("semantic_coverage", lambda ctx: [r.to_dict() for r in ctx.semantic.coverage]),
    RecordEmitter(
        "definition_evidence", lambda ctx: [r.to_dict() for r in ctx.semantic.definitions]
    ),
    RecordEmitter(
        "reference_evidence", lambda ctx: [r.to_dict() for r in ctx.semantic.references]
    ),
    RecordEmitter(
        "symbol_relationship_evidence",
        lambda ctx: [r.to_dict() for r in ctx.semantic.relationships],
    ),
    RecordEmitter(
        "external_symbol_evidence",
        lambda ctx: [r.to_dict() for r in ctx.semantic.external_symbols],
    ),
)
