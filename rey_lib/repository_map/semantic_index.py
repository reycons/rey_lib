"""Semantic reference evidence from a language's own indexer (backlog 872).

Rey's extractors decide which facts exist: every symbol, every edge. A
language's semantic indexer -- SCIP's, here -- knows what a reference *names*,
which a syntactic extractor cannot. This module runs the pinned indexers over
one repository and keeps what they say, losslessly, beside Rey's own facts:

* **definition evidence** -- a definition of a declaration Rey records, with
  the fields Rey's symbol identity resolves by (file, qualified name, name
  token position) and the producer's symbol name;
* **reference evidence** -- every occurrence the producer emits without the
  Definition role, with its whole range and raw roles (#1968 A6). It creates
  no edge: an edge meets its evidence only where their end positions match;
* **relationship evidence** -- every relationship the producer states, with
  its four flags, sourced where the producer states it: a document's symbol,
  local or not, or an external symbol (#1968 A2);
* **external symbol evidence** -- every symbol the producer describes without
  the repository defining it (#1968 A3);
* **coverage** -- per producer, whether it ran, failed or does not apply.

An occurrence or relationship identical to one already kept is counted, never
kept twice; two occurrences that differ under one key are conflicting
evidence, and the producer fails rather than choose between them. An external
symbol is described per producer run, and every distinct description is kept:
only an entry identical in every byte within one run is merged, and counted
(G2P2RC1).

Nothing here resolves anything. Publication correlates references with
definitions across every repository and resolves them to Rey ids; a symbol
name never survives as an identity.

**Positions.** Everything is converted to Rey's canonical position -- a
zero-based line and a UTF-8 byte offset -- before it is compared. A document
states its own encoding where it carries one; otherwise the measured encoding
of the exact pinned producer and version applies, and a producer with neither
yields no evidence at all and is recorded as failed. Nothing is inferred from
the text.

**Index-build only.** The indexers are the Node packages pinned in
``semantic_tools/``; the protobuf bindings are imported only when an index is
read. Nothing outside the repository-map scan reaches this module.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rey_lib.logs.app_logger import AppLogger
from rey_lib.repository_map.records import (
    DefinitionEvidence,
    ExternalSymbolEvidence,
    ReferenceEvidence,
    SemanticCoverage,
    SymbolRelationshipEvidence,
)

__all__ = [
    "MEASURED_POSITION_ENCODING",
    "PRODUCERS",
    "SemanticEvidence",
    "semantic_evidence",
]

logger = AppLogger(__name__)

#: Where the pinned indexers are declared and installed.
TOOLS = Path(__file__).with_name("semantic_tools")

#: How long one indexer run may take before its producer is recorded failed.
RUN_TIMEOUT_SECONDS = 1800

COVERAGE_RAN = "ran"
COVERAGE_FAILED = "failed"
COVERAGE_NOT_APPLICABLE = "not_applicable"

OCCURRENCE_LOCAL = "local"
OCCURRENCE_LOCAL_NO_DEFINITION = "local_no_definition"
OCCURRENCE_INDEXED = "indexed"
OCCURRENCE_EXTERNAL = "external"

#: SCIP SymbolRole.Definition.
_DEFINITION_ROLE = 0x1

#: The project version a Codebase without distribution metadata is indexed
#: under (#3051, P2-D3): fixed, so its symbols do not change with every commit.
_UNVERSIONED = "0"

#: The SCIP PositionEncoding values, by name, and the unit each counts.
_UTF8 = "UTF8CodeUnitOffsetFromLineStart"
_UTF16 = "UTF16CodeUnitOffsetFromLineStart"
_UTF32 = "UTF32CodeUnitOffsetFromLineStart"
_UNSPECIFIED = "UnspecifiedPositionEncoding"

#: The encoding each exact pinned producer emits, measured -- neither declares
#: one. Measured 2026-10-12 on a fixture with an emoji before the token, where
#: UTF-8, UTF-16 and UTF-32 offsets all differ: only UTF-16 slices out the
#: name, for both. A version change revalidates its entry before it is used
#: (tests/test_semantic_index.py fails until it is).
MEASURED_POSITION_ENCODING: dict[tuple[str, str], str] = {
    ("scip-python", "0.6.6"): _UTF16,
    ("scip-typescript", "0.4.0"): _UTF16,
}


@dataclass(frozen=True)
class Producer:
    """One pinned semantic indexer.

    Attributes:
        key: Its name, as coverage and evidence record it.
        package: Its npm package in ``semantic_tools/``.
        entry: Its executable, relative to the installed package.
        languages: The inventory languages it covers.
        standard_packages: The package names it gives the language's own
            library, as #866 observed them.
    """

    key: str
    package: str
    entry: str
    languages: frozenset[str]
    standard_packages: frozenset[str]


PRODUCERS: tuple[Producer, ...] = (
    Producer(
        key="scip-python",
        package="@sourcegraph/scip-python",
        entry="index.js",
        languages=frozenset({"Python"}),
        standard_packages=frozenset({"python-stdlib"}),
    ),
    Producer(
        key="scip-typescript",
        package="@sourcegraph/scip-typescript",
        entry="dist/src/main.js",
        languages=frozenset({"TypeScript", "TSX"}),
        standard_packages=frozenset({"typescript", "@types/node"}),
    ),
)


@dataclass
class SemanticEvidence:
    """One repository's semantic evidence.

    Attributes:
        coverage: One entry per producer.
        definitions: Definitions of declarations Rey records.
        references: Every reference occurrence the producers emitted.
        relationships: Every relationship they stated.
        external_symbols: Every symbol they described without defining it here.
    """

    coverage: list[SemanticCoverage] = field(default_factory=list)
    definitions: list[DefinitionEvidence] = field(default_factory=list)
    references: list[ReferenceEvidence] = field(default_factory=list)
    relationships: list[SymbolRelationshipEvidence] = field(default_factory=list)
    external_symbols: list[ExternalSymbolEvidence] = field(default_factory=list)


class _ProducerFailed(Exception):
    """A producer that applies could not yield evidence; the message says why."""


def semantic_evidence(
    repo_root: Path,
    file_languages: dict[str, str],
    import_roots: tuple[Path, ...] = (),
    *,
    scope: tuple[str, ...] = (),
    codebase_key: str | None = None,
) -> SemanticEvidence:
    """Run every applicable producer over one Codebase.

    A producer that fails yields no evidence and a ``failed`` coverage entry;
    indexing carries on without it. Rey's own resolution is unaffected either
    way.

    Args:
        repo_root: The repository checkout.
        file_languages: Each inventoried file in the Codebase's scope, by
            repository-relative path, with its language.
        import_roots: The source roots a producer may resolve imports
            against: the repositories of this publication, and nothing else.
        scope: The repository-relative paths the Codebase owns; empty is the
            whole checkout (#3051).
        codebase_key: The Codebase's stable key, which names a Python project
            that declares no distribution (#3051, P2-D3).

    Returns:
        The evidence and the coverage that qualifies it.
    """
    evidence = SemanticEvidence()
    for producer in PRODUCERS:
        if not any(language in producer.languages for language in file_languages.values()):
            evidence.coverage.append(
                SemanticCoverage(producer=producer.key, status=COVERAGE_NOT_APPLICABLE)
            )
            continue
        version = ""
        try:
            version = _provisioned_version(producer)
            logger.info("%s: running %s %s", repo_root.name, producer.key, version)
            produced = _produce(
                producer, version, repo_root, file_languages, import_roots,
                scope=scope, codebase_key=codebase_key,
            )
        except _ProducerFailed as failure:
            logger.warning("%s: %s failed: %s", repo_root.name, producer.key, failure)
            evidence.coverage.append(
                SemanticCoverage(
                    producer=producer.key,
                    producer_version=version,
                    status=COVERAGE_FAILED,
                    reason=str(failure),
                )
            )
            continue
        evidence.coverage.extend(produced.coverage)
        evidence.definitions.extend(produced.definitions)
        evidence.references.extend(produced.references)
        evidence.relationships.extend(produced.relationships)
        evidence.external_symbols.extend(produced.external_symbols)
    return evidence


def _provisioned_version(producer: Producer) -> str:
    """Return the version that will run, after proving it is the pinned one.

    The lockfile is the authority for which implementation runs; an installed
    package that differs from it, or none at all, fails the producer.

    Args:
        producer: The producer.

    Returns:
        Its pinned version.

    Raises:
        _ProducerFailed: Where the tool is not provisioned exactly as pinned.
    """
    lock_path = TOOLS / "package-lock.json"
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        pinned = lock["packages"][f"node_modules/{producer.package}"]["version"]
    except (OSError, ValueError, KeyError) as exc:
        raise _ProducerFailed(f"pin_unreadable: {exc}") from exc
    installed_path = TOOLS / "node_modules" / producer.package / "package.json"
    try:
        installed = json.loads(installed_path.read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError) as exc:
        raise _ProducerFailed("tool_not_installed") from exc
    if installed != pinned:
        raise _ProducerFailed(f"installed_{installed}_differs_from_pinned_{pinned}")
    if shutil.which("node") is None:
        raise _ProducerFailed("node_not_found")
    return str(pinned)


def _produce(
    producer: Producer,
    version: str,
    repo_root: Path,
    file_languages: dict[str, str],
    import_roots: tuple[Path, ...],
    *,
    scope: tuple[str, ...] = (),
    codebase_key: str | None = None,
) -> SemanticEvidence:
    """Run one producer over one Codebase and read what it says.

    Args:
        producer: The producer.
        version: Its pinned version.
        repo_root: The repository checkout.
        file_languages: Inventoried files in scope by path, with language.
        import_roots: The publication's source roots.
        scope: The repository-relative paths the Codebase owns.
        codebase_key: The Codebase's stable key.

    Returns:
        This producer's evidence, with its one coverage entry.

    Raises:
        _ProducerFailed: Where it cannot run, or its output cannot be read.
    """
    documents: list[tuple[str, Any]] = []
    external_symbols: list[tuple[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="rey_semantic_") as scratch:
        projects = _project_dirs(producer, repo_root, file_languages, scope)
        for ordinal, (project_dir, target) in enumerate(projects):
            output = Path(scratch) / f"{ordinal}.scip"
            _run(producer, version, repo_root, project_dir, output, import_roots,
                 target=target, codebase_key=codebase_key)
            index = _read_index(output)
            reported = (index.metadata.tool_info.name, index.metadata.tool_info.version)
            if reported != (producer.key, version):
                raise _ProducerFailed(f"producer_reports_{reported[0]}_{reported[1]}")
            # --target-only reports paths relative to the target (measured
            # 2026-12-22, scip-python 0.6.6), so they are placed under it. The
            # same name is the run's: what the run describes is kept under it.
            prefix = target if target is not None else project_dir.relative_to(repo_root).as_posix()
            for document in index.documents:
                if prefix == ".":
                    path = document.relative_path
                elif not document.relative_path and (repo_root / prefix).is_file():
                    # A file scope path: the producer states the file's own document
                    # with an empty path, and the file is that document.
                    path = prefix
                else:
                    path = f"{prefix}/{document.relative_path}"
                documents.append((path, document))
            external_symbols.extend((prefix, information) for information in index.external_symbols)

    return _read_documents(
        producer, version, repo_root, file_languages, documents,
        external_symbols=external_symbols,
    )


def _project_dirs(
    producer: Producer,
    repo_root: Path,
    file_languages: dict[str, str],
    scope: tuple[str, ...] = (),
) -> list[tuple[Path, str | None]]:
    """Return where one producer is run, and the target it is confined to.

    Python is indexed from the checkout root: the whole checkout, or each scope
    path as its ``--target-only`` target (#3051, P2-D3). TypeScript is indexed
    once per project, a project being the nearest ``tsconfig.json`` on disk at
    or above an inventoried TypeScript file, searched up to the checkout root
    and never above it (G2P2RC1 P2-D4). Only the Codebase's own files start a
    search; what a project indexes beyond them is no evidence here
    (``_read_documents``). A configuration file is not inventoried, so it is
    looked for where it is.

    Args:
        producer: The producer.
        repo_root: The repository checkout.
        file_languages: Inventoried files in scope by path.
        scope: The repository-relative paths the Codebase owns.

    Returns:
        Each run's directory and target, the target None where the run is not
        confined.

    Raises:
        _ProducerFailed: Where TypeScript files exist but no project declares them.
    """
    if producer.key != "scip-typescript":
        return [(repo_root, target) for target in scope] or [(repo_root, None)]
    projects: set[Path] = set()
    for path, language in file_languages.items():
        if language not in producer.languages:
            continue
        project = _nearest_configuration((repo_root / path).parent, repo_root)
        if project is not None:
            projects.add(project)
    if not projects:
        raise _ProducerFailed("no_tsconfig")
    return [(project, None) for project in sorted(projects)]


def _nearest_configuration(directory: Path, bound: Path) -> Path | None:
    """Return the nearest directory holding a tsconfig.json, searching no higher than bound.

    A configuration is one of the checkout's own files: a regular file at its own
    place in the checkout, so that its resolved path is exactly that place under
    the resolved bound. A symbolic link -- the file itself or any directory between
    it and the bound, wherever it points -- is passed over as absent, with no
    exception for a link resolving inside the checkout (G2P2RC1 P2-D4; owner
    G2P2D5 item 3). A search whose start does not resolve inside the bound finds
    nothing, and probes nothing: it never goes above the checkout root.

    Args:
        directory: Where the search starts.
        bound: The highest directory searched.

    Returns:
        The directory, or None where none up to the bound holds one.
    """
    root = bound.resolve()
    if not directory.is_relative_to(bound) or not directory.resolve().is_relative_to(root):
        return None
    for candidate in (directory, *directory.parents):
        configuration = candidate / "tsconfig.json"
        if (configuration.is_file()
                and configuration.resolve() == root / configuration.relative_to(bound)):
            return candidate
        if candidate == bound:
            return None
    return None


def _run(
    producer: Producer,
    version: str,
    repo_root: Path,
    project_dir: Path,
    output: Path,
    import_roots: tuple[Path, ...],
    *,
    target: str | None = None,
    codebase_key: str | None = None,
) -> None:
    """Run one pinned indexer in one project directory.

    scip-python names the project by the repository's own distribution name
    and version: that is how every other repository's installed copy names it,
    which is what lets independently produced symbol names line up across
    repositories. A Codebase with no distribution is named by its own key at a
    fixed version (#3051, P2-D3). Name and version are inputs to the producer,
    never identity.

    Args:
        producer: The producer.
        version: Its pinned version.
        repo_root: The repository checkout.
        project_dir: Where to run it.
        output: Where it writes its index.
        import_roots: The publication's source roots.
        target: The scope path a scip-python run is confined to, or None.
        codebase_key: The Codebase's stable key.

    Raises:
        _ProducerFailed: Where it cannot be started, fails or times out.
    """
    entry = TOOLS / "node_modules" / producer.package / producer.entry
    command = ["node", str(entry), "index", "--output", str(output)]
    if producer.key == "scip-python":
        name, project_version = _distribution(repo_root, codebase_key)
        command += ["--project-name", name, "--project-version", project_version]
        if target is not None:
            command += ["--target-only", target]
    # scip-python resolves imports against the first python on PATH. That is
    # the interpreter running this scan, whatever shell launched it -- so the
    # repositories installed beside the indexer are the ones it resolves to.
    environment = dict(os.environ)
    environment["PATH"] = os.pathsep.join(
        [str(Path(sys.executable).parent), environment.get("PATH", "")]
    )
    # pyright reads sys.path and runs no import hooks, so a repository
    # installed editable through a setuptools finder -- rey_lib, here -- is
    # invisible to it. The producer is given exactly this publication's
    # checkouts as its import path, replacing whatever the machine has: the
    # same local packages the development environment makes importable, and
    # no unrelated source tree. Only this subprocess sees it.
    environment["PYTHONPATH"] = os.pathsep.join(str(root) for root in import_roots)
    logger.debug("Running %s %s in %s", producer.key, version, project_dir)
    try:
        completed = subprocess.run(
            command,
            cwd=project_dir,
            env=environment,
            capture_output=True,
            text=True,
            timeout=RUN_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise _ProducerFailed(f"timed_out_after_{RUN_TIMEOUT_SECONDS}s") from exc
    except OSError as exc:
        raise _ProducerFailed(f"could_not_start: {exc}") from exc
    if completed.returncode != 0 or not output.exists():
        tail = (completed.stderr or completed.stdout or "").strip().splitlines()[-1:]
        raise _ProducerFailed(f"exited_{completed.returncode}: {' '.join(tail)}")


def _distribution(repo_root: Path, codebase_key: str | None = None) -> tuple[str, str]:
    """Return the project name and version a checkout is indexed under.

    Args:
        repo_root: The repository checkout.
        codebase_key: The Codebase's stable key, or None.

    Returns:
        Name and version from its ``pyproject.toml``; where it has none, the
        Codebase key at the fixed version (#3051, P2-D3).

    Raises:
        _ProducerFailed: Where a pyproject.toml declares neither, or there is
            none and no Codebase key.
    """
    if codebase_key and not (repo_root / "pyproject.toml").exists():
        return codebase_key, _UNVERSIONED
    try:
        project = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
        return str(project["project"]["name"]), str(project["project"]["version"])
    except (OSError, ValueError, KeyError) as exc:
        raise _ProducerFailed("no_distribution_metadata") from exc


def _read_index(output: Path) -> Any:
    """Parse one SCIP index through the generated bindings.

    Imported here, not at module level: the bindings need the protobuf
    runtime, which only an index build installs.

    Args:
        output: The index file.

    Returns:
        The parsed ``scip.Index``.

    Raises:
        _ProducerFailed: Where protobuf is absent or the file does not parse.
    """
    try:
        from google.protobuf.message import DecodeError

        from rey_lib.repository_map import scip_pb2
    except ImportError as exc:
        raise _ProducerFailed("protobuf_not_installed") from exc
    index = scip_pb2.Index()
    try:
        index.ParseFromString(output.read_bytes())
    except (OSError, DecodeError) as exc:
        raise _ProducerFailed(f"index_unreadable: {type(exc).__name__}") from exc
    return index


def _read_documents(
    producer: Producer,
    version: str,
    repo_root: Path,
    file_languages: dict[str, str],
    documents: list[tuple[str, Any]],
    external_symbols: list[tuple[str, Any]] | tuple[tuple[str, Any], ...] = (),
) -> SemanticEvidence:
    """Convert one producer's documents and external symbols into evidence.

    Args:
        producer: The producer.
        version: Its pinned version.
        repo_root: The repository checkout.
        file_languages: Inventoried files in scope by path, with language.
        documents: Each document with its repository-relative path.
        external_symbols: The indexes' external SymbolInformation entries,
            each with the name of the run that described it.

    Returns:
        This producer's evidence, with its one coverage entry.

    Raises:
        _ProducerFailed: Where a document's position encoding is unknown, or
            the producer's output conflicts with itself.
    """
    from rey_lib.repository_map import scip_pb2

    read: list[tuple[str, list[tuple[Any, int, int, int, int]], set[str]]] = []
    encodings: set[str] = set()
    refused = 0
    out_of_scope = 0
    defined: set[str] = set()
    # Per document with locals: the published symbol named at each position.
    published: dict[str, dict[tuple[int, int], str]] = {}
    # What the producer says each defined symbol is documented as: the
    # SymbolInformation entries, kept in the producer's own order and unsplit
    # (#3047). Never interpreted, only carried beside the definition. A document
    # may state a symbol more than once; each statement is kept in the order it
    # was made (#3097), and one repeated byte for byte states nothing new.
    statements: dict[tuple[str, str], list[tuple[str, ...]]] = {}
    # Each SymbolInformation that states relationships, with its document's
    # path: the document is where the producer states them (A2).
    stated: list[tuple[str, Any]] = []
    for path, document in documents:
        # The Codebase's scope: a document for a file this Codebase does not
        # inventory in the producer's languages belongs to no fact here. A
        # TypeScript program reaching into another Codebase's files is that
        # Codebase's evidence, and its own run states it. Each is counted.
        if file_languages.get(path) not in producer.languages:
            out_of_scope += 1
            continue
        for information in document.symbols:
            if information.documentation:
                stated_before = statements.setdefault((path, information.symbol), [])
                statement = tuple(information.documentation)
                if statement not in stated_before:
                    stated_before.append(statement)
            if information.relationships:
                stated.append((path, information))
        declared = scip_pb2.PositionEncoding.Name(document.position_encoding)
        encoding = (
            declared if declared != _UNSPECIFIED
            else MEASURED_POSITION_ENCODING.get((producer.key, version))
        )
        if encoding is None:
            raise _ProducerFailed("unknown_position_encoding")
        encodings.add(encoding)
        lines = _source_lines(repo_root / path)
        converted: list[tuple[Any, int, int, int, int]] = []
        # A local symbol is only a local binding where this document defines
        # it. Without a definition here the producer named the occurrence and
        # bound it to nothing (scip-python does this for builtins it special-
        # cases, such as len and isinstance, and for genuinely undefined names).
        defined_locals = {
            occurrence.symbol for occurrence in document.occurrences
            if occurrence.symbol.startswith("local ")
            and occurrence.symbol_roles & _DEFINITION_ROLE
        }
        for occurrence in document.occurrences:
            position = _canonical_range(occurrence, lines, encoding)
            if position is None:
                refused += 1
                continue
            converted.append((occurrence, *position))
            if occurrence.symbol_roles & _DEFINITION_ROLE:
                defined.add(occurrence.symbol)
        if defined_locals:
            published[path] = _published_names(repo_root / path, file_languages[path], path)
        read.append((path, converted, defined_locals))

    # Every entry of every distinct statement, in the order stated: an entry is
    # never joined to another, and none is dropped for being stated after one.
    documentation: dict[tuple[str, str], tuple[str, ...]] = {
        key: tuple(entry for statement in held for entry in statement)
        for key, held in statements.items()
    }

    evidence = SemanticEvidence()
    occurrences = 0
    duplicates = 0
    # SCIP gives an occurrence no identity of its own: it is a range, a symbol,
    # roles and metadata, and a producer may repeat one -- scip-typescript 0.4.0
    # does, for some library types. A reference is kept once per the identity
    # its record owns (file, whole range, symbol, roles, producer), so
    # occurrences differing in any of those are distinct facts, however their
    # ends coincide. A definition is kept per (file, name start, symbol), the
    # identity definition evidence has. A repeat identical
    # to the first in every field the producer emitted is counted; one under the
    # same key that differs elsewhere -- in metadata this reader does not keep,
    # or a definition's end -- is conflicting evidence, and nothing is chosen
    # between the two (#1968 A6).
    kept: dict[tuple[Any, ...], tuple[int, int, bytes]] = {}
    for path, converted, defined_locals in read:
        for occurrence, start_line, start_column, end_line, end_column in converted:
            occurrences += 1
            symbol = occurrence.symbol
            roles = occurrence.symbol_roles
            is_definition = bool(roles & _DEFINITION_ROLE)
            qualified = None
            reference = None
            if is_definition:
                # A local is a definition only where it names a published symbol.
                qualified = (published.get(path, {}).get((start_line, start_column))
                             if symbol.startswith("local ") else _qualified_name(symbol))
                if qualified is None:
                    continue
                key: tuple[Any, ...] = ("definition", path, start_line, start_column, symbol)
            else:
                package = _package(symbol)
                reference = ReferenceEvidence(
                    source_path=path,
                    end_line=end_line,
                    end_column=end_column,
                    symbol=symbol,
                    occurrence_kind=(
                        (OCCURRENCE_LOCAL if symbol in defined_locals
                         else OCCURRENCE_LOCAL_NO_DEFINITION)
                        if symbol.startswith("local ")
                        else OCCURRENCE_INDEXED if symbol in defined
                        else OCCURRENCE_EXTERNAL
                    ),
                    package=package,
                    is_standard_library=package in producer.standard_packages,
                    producer=producer.key,
                    start_line=start_line,
                    start_column=start_column,
                    symbol_roles=roles,
                )
                key = ("reference", reference.identity)
            emitted = scip_pb2.Occurrence()
            emitted.CopyFrom(occurrence)
            emitted.ClearField("range")
            whole = (end_line, end_column, emitted.SerializeToString(deterministic=True))
            previous = kept.get(key)
            if previous is not None:
                if previous != whole:
                    raise _ProducerFailed(
                        f"conflicting_occurrence: {path}:{start_line}:{start_column}:{symbol}"
                    )
                duplicates += 1
                continue
            kept[key] = whole
            if reference is not None:
                evidence.references.append(reference)
            elif qualified is not None:
                evidence.definitions.append(DefinitionEvidence(
                    source_path=path,
                    qualified_name=qualified,
                    name_line=start_line,
                    name_column=start_column,
                    symbol=symbol,
                    producer=producer.key,
                    documentation=documentation.get((path, symbol)),
                ))

    # A relationship is sourced where the producer states it (A2). A document's
    # SymbolInformation belongs to that document, so its source is (document,
    # symbol): SCIP's document-scoped identity, the only one a local symbol
    # has, and one that needs no definition occurrence -- SCIP lets a document
    # describe a symbol it defines once, several times or not at all.
    stated_relationships = [
        _relationship(producer, path, information.symbol, relationship)
        for path, information in stated
        for relationship in information.relationships
    ]
    # An external symbol is kept per description, per run (A3, G2P2RC1
    # P2-D2): a run describes a symbol as its own context shows it, and two
    # runs -- or one -- may describe it differently, so each distinct
    # description is its own fact, identified by (run, symbol, digest of the
    # whole entry). Only an entry identical in every byte to one already kept
    # from the same run is merged, and counted; nothing is chosen between
    # descriptions. An entry naming a local symbol is refused first and
    # counted apart: a local belongs to one document, which an external entry
    # does not name, so it is neither published as external nor given an
    # owner. Only that entry is refused -- the occurrences naming the local
    # are evidence of their own and stay.
    described: set[tuple[str, bytes]] = set()
    duplicate_external_symbols = 0
    refused_external_symbols = 0
    for run, information in external_symbols:
        if information.symbol.startswith("local "):
            refused_external_symbols += 1
            continue
        whole = information.SerializeToString(deterministic=True)
        if (run, whole) in described:
            duplicate_external_symbols += 1
            continue
        described.add((run, whole))
        digest = hashlib.sha256(whole).hexdigest()
        evidence.external_symbols.append(_external_symbol(producer, run, digest, information))
        stated_relationships.extend(
            _relationship(producer, None, information.symbol, relationship,
                          source_producer_run=run, source_description_digest=digest)
            for relationship in information.relationships
        )
    # A relationship stated again under the identity its record owns -- a
    # document repeating a symbol's SymbolInformation -- is kept once, counted.
    seen_relationships: set[tuple[Any, ...]] = set()
    duplicate_relationships = 0
    for relationship in stated_relationships:
        if relationship.identity in seen_relationships:
            duplicate_relationships += 1
            continue
        seen_relationships.add(relationship.identity)
        evidence.relationships.append(relationship)
    evidence.coverage.append(SemanticCoverage(
        producer=producer.key,
        producer_version=version,
        status=COVERAGE_RAN,
        position_encoding=",".join(sorted(encodings)),
        documents=len(read),
        out_of_scope_documents=out_of_scope,
        occurrences=occurrences,
        refused_occurrences=refused,
        duplicate_occurrences=duplicates,
        duplicate_relationships=duplicate_relationships,
        duplicate_external_symbols=duplicate_external_symbols,
        refused_external_symbols=refused_external_symbols,
    ))
    return evidence


def _published_names(path: Path, language: str, source_path: str) -> dict[tuple[int, int], str]:
    """Return each published symbol's qualified name by its name position.

    A compiler local is document scoped and states no qualified name, so the
    declaration it defines is known by where its name stands. A position two
    symbols share names neither.
    """
    from rey_lib.repository_map.js_extractor import extract_js_symbols, supported_js_languages
    from rey_lib.repository_map.python_extractor import extract_python_symbols

    extract = (extract_js_symbols if language in supported_js_languages()
               else extract_python_symbols)
    held: dict[tuple[int, int], set[str]] = {}
    for one in extract(path, language, source_path).symbols:
        if one.name_line is not None:
            held.setdefault((one.name_line, one.name_column), set()).add(one.qualified_name)
    return {position: next(iter(names)) for position, names in held.items() if len(names) == 1}


def _relationship(
    producer: Producer,
    source_path: str | None,
    source_symbol: str,
    relationship: Any,
    *,
    source_producer_run: str | None = None,
    source_description_digest: str | None = None,
) -> SymbolRelationshipEvidence:
    """Return one stated relationship as evidence, its four flags as emitted.

    Args:
        producer: The producer.
        source_path: The document stating it, or None for an external source.
        source_symbol: The producer's symbol for the source, local or not.
        relationship: The SCIP Relationship.
        source_producer_run: For an external source, the run that described it.
        source_description_digest: For an external source, its description's digest.

    Returns:
        The evidence.
    """
    return SymbolRelationshipEvidence(
        source_path=source_path,
        source_symbol=source_symbol,
        symbol=relationship.symbol,
        is_reference=relationship.is_reference,
        is_implementation=relationship.is_implementation,
        is_type_definition=relationship.is_type_definition,
        is_definition=relationship.is_definition,
        producer=producer.key,
        source_producer_run=source_producer_run,
        source_description_digest=source_description_digest,
    )


def _external_symbol(
    producer: Producer, producer_run: str, description_digest: str, information: Any,
) -> ExternalSymbolEvidence:
    """Return one external SymbolInformation as evidence, every field as given.

    Args:
        producer: The producer.
        producer_run: The run that described it.
        description_digest: SHA-256, hex, of the whole entry's deterministic
            serialization.
        information: The SCIP SymbolInformation.

    Returns:
        The evidence; a field the producer left empty is None.
    """
    from rey_lib.repository_map import scip_pb2

    return ExternalSymbolEvidence(
        symbol=information.symbol,
        package=_package(information.symbol),
        kind=scip_pb2.SymbolInformation.Kind.Name(information.kind),
        display_name=information.display_name or None,
        documentation=tuple(information.documentation) or None,
        signature_documentation=(
            information.signature_documentation.text
            if information.HasField("signature_documentation") else None
        ),
        enclosing_symbol=information.enclosing_symbol or None,
        producer=producer.key,
        producer_run=producer_run,
        description_digest=description_digest,
    )


def _source_lines(path: Path) -> list[str]:
    """Return a file's lines, split at CR LF, CR and LF only.

    Args:
        path: A source file.

    Returns:
        Its lines; empty where it cannot be read as UTF-8.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _canonical_range(
    occurrence: Any, lines: list[str], encoding: str
) -> tuple[int, int, int, int] | None:
    """Return an occurrence's range in Rey's canonical position, or None.

    Supported: the ``range`` field in its two SCIP forms, three elements
    (single line) or four. The typed range fields and any other length are
    refused rather than reinterpreted, as is a position past its line.

    Args:
        occurrence: A ``scip.Occurrence``.
        lines: The document's source lines.
        encoding: The unit its columns count.

    Returns:
        Start line, start byte, end line, end byte -- or None.
    """
    if occurrence.HasField("single_line_range") or occurrence.HasField("multi_line_range"):
        return None
    values = list(occurrence.range)
    if len(values) == 3:
        start_line, start_unit, end_unit = values
        end_line = start_line
    elif len(values) == 4:
        start_line, start_unit, end_line, end_unit = values
    else:
        return None
    if not (0 <= start_line < len(lines) and 0 <= end_line < len(lines)):
        return None
    start = _byte_offset(lines[start_line], start_unit, encoding)
    end = _byte_offset(lines[end_line], end_unit, encoding)
    if start is None or end is None:
        return None
    return start_line, start, end_line, end


def _byte_offset(line: str, offset: int, encoding: str) -> int | None:
    """Return a column, counted in ``encoding``'s units, as a UTF-8 byte offset.

    Args:
        line: The source line.
        offset: The column in the producer's units.
        encoding: The SCIP PositionEncoding name.

    Returns:
        The UTF-8 byte offset, or None where the column is not on a character
        boundary within the line, or the encoding is not one of the three.
    """
    widths = {
        _UTF8: lambda character: len(character.encode("utf-8")),
        _UTF16: lambda character: 2 if ord(character) > 0xFFFF else 1,
        _UTF32: lambda character: 1,
    }
    width = widths.get(encoding)
    if width is None:
        return None
    units = 0
    for index, character in enumerate(line):
        if units == offset:
            return len(line[:index].encode("utf-8"))
        if units > offset:
            return None
        units += width(character)
    return len(line.encode("utf-8")) if units == offset else None


def _package(symbol: str) -> str:
    """Return the package a SCIP symbol is named under, or empty for a local.

    A global symbol is ``<scheme> <manager> <package> <version> <descriptors>``.

    Args:
        symbol: A SCIP symbol name.

    Returns:
        The package name.
    """
    parts = symbol.split(" ", 4)
    return parts[2] if len(parts) == 5 and not symbol.startswith("local ") else ""


def _qualified_name(symbol: str) -> str | None:
    """Return the qualified name Rey would give a SCIP definition, or None.

    The descriptors are read by the SCIP grammar. Namespaces (the module path)
    are dropped, since the defining file already says which module this is;
    types, terms and methods join with dots, as Rey qualifies a method by its
    class. Anything Rey does not record as a symbol answers None: a parameter,
    a type parameter, or a meta or macro descriptor. Nested callable descriptors
    keep their lexical owner; the existing inventory decides which are recorded.

    Args:
        symbol: A global SCIP symbol name.

    Returns:
        The qualified name, or None.
    """
    descriptors = _descriptors(symbol)
    if not descriptors:
        return None
    named = [(name, kind) for name, kind in descriptors if kind != "namespace"]
    if not named or any(kind not in ("type", "term", "method") for _name, kind in named):
        return None
    return ".".join(name for name, _kind in named)


#: The descriptor suffixes that end a plain descriptor, and the kind each marks.
_SUFFIX_KINDS = {"/": "namespace", "#": "type", ".": "term", ":": "meta", "!": "macro"}


def _descriptors(symbol: str) -> list[tuple[str, str]] | None:
    """Parse a SCIP symbol's descriptors into (name, kind) pairs.

    Args:
        symbol: A global SCIP symbol name.

    Returns:
        The descriptors, or None where the symbol does not parse.
    """
    parts = symbol.split(" ", 4)
    if len(parts) != 5:
        return None
    text = parts[4]
    descriptors: list[tuple[str, str]] = []
    at = 0
    try:
        while at < len(text):
            if text[at] in "([":
                closing = ")" if text[at] == "(" else "]"
                name, at = _descriptor_name(text, at + 1)
                if text[at] != closing:
                    return None
                descriptors.append((name, "parameter" if closing == ")" else "type_parameter"))
                at += 1
                continue
            name, at = _descriptor_name(text, at)
            if text[at] == "(":
                close = text.index(")", at)
                if text[close + 1] != ".":
                    return None
                descriptors.append((name, "method"))
                at = close + 2
                continue
            kind = _SUFFIX_KINDS.get(text[at])
            if kind is None:
                return None
            descriptors.append((name, kind))
            at += 1
    except (IndexError, ValueError):
        return None
    return descriptors


def _descriptor_name(text: str, at: int) -> tuple[str, int]:
    """Read one descriptor name -- plain, or backtick-escaped -- at an offset.

    Args:
        text: The descriptor text.
        at: Where the name begins.

    Returns:
        The name and the offset just past it.

    Raises:
        ValueError: Where no name is there.
        IndexError: Where a backtick name is not closed.
    """
    if text[at] == "`":
        name: list[str] = []
        at += 1
        while True:
            if text[at] == "`":
                if at + 1 < len(text) and text[at + 1] == "`":
                    name.append("`")
                    at += 2
                    continue
                return "".join(name), at + 1
            name.append(text[at])
            at += 1
    end = at
    while end < len(text) and (text[end].isalnum() or text[end] in "_+-$"):
        end += 1
    if end == at:
        raise ValueError(f"no descriptor name at {at}")
    return text[at:end], end
