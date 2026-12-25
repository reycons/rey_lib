"""A physical file, what kind of file it is, and the file system objects beside it (#1133, #3118).

``File`` is the root of the file domain. Every physical file is a File: it has
a path and an encoding, carries its governed identity when something governs
it, is shown as bounded, display-safe Content, and can be moved, kicked out
and governed whatever its format. What a file IS -- which format it is -- is
also answered here, once:

    File                     any physical file; an unrecognised one is just this,
    │                        and a Python, YAML, text or JSON document is a File
    │                        that answers its format token
    └── DataFile             a format with record / data semantics
        └── DelimitedHeaderFile, ExcelDataFile, JsonDataFile, JsonlFile, ...

A subclass adds the semantics of its format; it never competes with File for
what belongs to every file. ``File.for_path`` is the one construction and
type-resolution path: a declared ``file_type`` wins, otherwise the suffix
decides, and a file neither names is a plain File rather than a pretend
DataFile. Asked of File itself, an existing JSON file is looked at to tell a
table (a JsonDataFile) from a document (a File).

File is one entry of the file system object model (#3118). FileSystemEntry is
the instantiable base every entry shares (FS1, #3121; FS2, #3127; FS3, #3129): it holds
the path and the repr of every entry, observes what is at that path, and moves, copies
and deletes what is at it; directory copy and deletion are deferred. Directory creates
itself (FS4, #3135) and lists its children and matching files (FS5, #3136). The other
classes are shells: each states whether it is abstract or concrete, and no identity,
property or behaviour of its own yet.

    FileSystemObject         abstract: anything a file system holds or is
    ├── FileSystemEntry      instantiable base: one entry in a directory tree;
    │   │                    holds its path and repr; observes, moves, copies and
    │   │                    deletes what is at the path
    │   ├── File             (above)
    │   ├── Directory        concrete; inherits path, repr, observations and mutations;
    │   │                    creates the directory at the path and lists what it holds
    │   └── SymbolicLink     concrete; inherits path, repr, observations and mutations
    ├── FileSystem           concrete
    └── Volume               concrete

    FileSystemWatcher, FileSystemEvent   concrete; independent of the hierarchy
"""

from __future__ import annotations

import base64
import importlib
import mimetypes
import os
import pkgutil
import re
import shutil
import threading

from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Callable, Final, Iterable, Mapping
from urllib.parse import unquote, urlsplit

from rey_lib.errors.error_utils import AppError
from rey_lib.content import Content
from rey_lib.files import primitive_file_io
from rey_lib.files.file_utils import bounded_text_preview, is_hidden_path
from rey_lib.viewers.language import classify_text_language

__all__ = [
    "DEFAULT_ENCODING", "Directory", "File", "FileSystem", "FileSystemEntry",
    "FileSystemEvent", "FileSystemObject", "FileSystemWatcher", "SECRET_NAME_PATTERNS",
    "SymbolicLink", "Volume", "file_format",
]

#: What the loader already defaults to, kept so nothing changes by moving.
DEFAULT_ENCODING = "utf-8-sig"

#: Filenames whose contents a File never shows as text: secret-like by name.
SECRET_NAME_PATTERNS: Final[tuple[str, ...]] = (
    ".env",
    "*.env",
    "*.pem",
    "*.key",
    "*secret*",
    "*credential*",
    "*credentials*",
)

#: Filename suffix -> the file_type token that names the format.
#:
#: Suffixes only, and only where the suffix genuinely names the format. A
#: caller that knows better declares a file_type and is believed. Every token
#: here is one a registered File subclass answers to.
_SUFFIX_FILE_TYPES: dict[str, str] = {
    ".csv":   "CSV",
    ".json":  "JSON",
    ".jsonl": "JSONL",
    ".ndjson": "NDJSON",
    ".xls":   "XLS",
    ".xlsx":  "XLSX",
    ".xlsb":  "XLSB",
    ".xlsm":  "XLSM",
    ".py":    "PYTHON",
    ".yaml":  "YAML",
    ".yml":   "YAML",
    ".txt":   "TEXT",
    ".text":  "TEXT",
}

#: Filename suffix -> the format it names where no registered File subclass
#: claims that format (#1215). The file is a plain File -- its ``file_type`` stays
#: empty -- and its format is still a fact about it. Added only where the format
#: is established, never as a guess.
_SUFFIX_FORMATS: dict[str, str] = {
    ".htm": "html",
    ".html": "html",
    ".sql": "sql",
    ".md":  "md",
    ".log": "log",
    ".ts":  "ts",
}

#: Registered tokens whose format is not the token itself (#1215): the format,
#: named by its file suffix. Aliases converge (DELIMITED_HEADER -> csv, NDJSON ->
#: jsonl); PYTHON is py. Every other registered token is its own format, in lower case.
_TOKEN_FORMATS: dict[str, str] = {
    "DELIMITED_HEADER": "csv",
    "NDJSON": "jsonl",
    "PYTHON": "py",
}

#: Format token -> the class that is that format.
_FORMATS: dict[str, type["File"]] = {}
_DISCOVERED = False

#: File facts the contract returns, carried as read-only context.
#:
#: Named rather than "every column that is not something else": a list that
#: absorbed whatever arrived would silently acquire meaning from a contract
#: change nobody read.
_FILE_FACTS: tuple[str, ...] = (
    "base_path", "file_name", "file_extension", "checksum_sha256",
    "size_bytes", "source_name", "record_type", "action", "status",
    "result", "mutated_ts", "classification", "is_classified",
    "file_type_key", "file_type_name", "signature", "type_header_definition",
    "key_fields", "filename_match", "data_profile_key", "profile_row_count",
    # The working mutation's conversion provenance -- sanitize reads its
    # operator to tell an Excel-generated CSV from a delivered one -- and the
    # MANIFEST's data profile key, which profiling builds on. Not the
    # same-named data_profile_key above: that is the file type's profile and
    # is empty until a profile exists (backlog 619).
    "conversion", "manifest_data_profile_key",
    # The ORIGINAL file (backlog 624): where it was inventoried -- its inbox is
    # that path's directory -- and where it physically is now, at which state.
    # Carried on the DataFile so a failing operation can move the original
    # without reaching back here.
    "manifest_path", "original_path", "original_mutation_id",
)


def file_format(*file_types: str) -> Callable[[type["File"]], type["File"]]:
    """Register the decorated class -- File or a subclass -- as these tokens' format.

    One module per format registers itself, so a new format needs no change to
    any existing module.

    Args:
        file_types: One or more tokens, matched case-insensitively. A format
            with aliases -- JSONL and NDJSON are one format under two names --
            registers both here rather than normalising them somewhere else.

    Returns:
        The decorator, which registers and returns the class unchanged.
    """
    def _decorator(subtype: type[File]) -> type[File]:
        for token in file_types:
            _FORMATS[token.strip().upper()] = subtype
        return subtype

    return _decorator


def _discover() -> None:
    """Import every format module once so each subclass self-registers.

    Lazy, on first resolution, so this module finishes importing before the
    format modules that import File from it are loaded.
    """
    global _DISCOVERED
    if _DISCOVERED:
        return
    _DISCOVERED = True
    package = importlib.import_module("rey_lib.files.data_file")
    for module in pkgutil.iter_modules(package.__path__):
        if module.name != "base":
            importlib.import_module(f"{package.__name__}.{module.name}")


def resolved_as(restated: File, original: File) -> File:
    """``restated``, holding the type ``original`` was resolved as.

    For restating one file: construction alone answers the suffix's type, which
    loses a declared one.
    """
    restated._file_type = original._file_type
    return restated


class FileSystemObject:
    """Abstract shell (#3118): anything a file system holds or is.

    The root of the file system object model. It states no identity, property or
    behaviour yet; each belongs to a later, separately authorized increment.
    """


class FileSystemEntry(FileSystemObject):
    """Instantiable base (#3118; FS1, #3121; FS2, #3127; FS3, #3129): one entry in a
    directory tree -- a file, a directory or a link.

    It owns the path and the repr of the entry, the observation of what is at that
    path, and the move, copy and delete of what is at it, and nothing else. The path is
    the lexical location the entry was constructed with, kept as given: never resolved,
    authorized or checked here, and not a unique physical identity -- one physical file
    can be reached through more than one location. It is a plain instance attribute.
    Making an entry touches no file system. Each observation -- exists, is_file, is_dir and
    stat -- delegates to pathlib when it is called, follows a symbolic link and is never
    cached; an observation is not authorization and records nothing. Each mutation --
    move_to, copy_to and delete -- acts on the file system when it is called, delegates to
    pathlib or shutil, creates no directory, and authorizes, governs and records nothing;
    copy_to returns a plain FileSystemEntry at the destination. Directory copy and
    directory deletion are deferred: on a directory, copy_to and delete raise what
    shutil.copyfile and Path.unlink raise. Authorization belongs to the host, through
    PathResolver; governance and operation recording belong to their own owners.
    """

    def __init__(self, path: Path) -> None:
        """Hold the path of the entry: ``path`` as given, converted to a ``Path``.

        Args:
            path: The location of the entry. Never resolved, authorized or checked.
        """
        # The location as given: no resolution, authorization or existence check.
        self.path = Path(path)

    def __repr__(self) -> str:
        """Name the kind of entry and the entry, for a failure that has to be read."""
        return f"{type(self).__name__}({self.path.name!r})"

    def exists(self) -> bool:
        """Whether something exists at the path.

        Delegates to ``Path.exists`` when called and promises nothing beyond it: a symbolic
        link is followed, so a dangling link answers False. Never cached.
        """
        return self.path.exists()

    def is_file(self) -> bool:
        """Whether a file is at the path.

        Delegates to ``Path.is_file`` when called and promises nothing beyond it: a symbolic
        link is followed. Never cached.
        """
        return self.path.is_file()

    def is_dir(self) -> bool:
        """Whether a directory is at the path.

        Delegates to ``Path.is_dir`` when called and promises nothing beyond it: a symbolic
        link is followed. Never cached.
        """
        return self.path.is_dir()

    def stat(self) -> os.stat_result:
        """The file system's facts about what is at the path.

        Delegates to ``Path.stat`` when called: a symbolic link is followed, nothing is
        cached, and it raises what ``Path.stat`` raises, such as FileNotFoundError for a
        path with nothing at it. For a directory, ``st_size`` is what the file system
        reports for the directory entry, not the size of its contents.
        """
        return self.path.stat()

    def move_to(self, destination: Path) -> FileSystemEntry:
        """Move what is at the path to the destination, and answer this entry there.

        Delegates to ``Path.replace`` when called and promises nothing beyond it: a file at
        the destination is overwritten, a symbolic link is moved itself rather than its
        target, and no directory is created. On success the path becomes the destination
        and this entry is answered; when it raises, such as FileNotFoundError for a missing
        source or destination parent, the path is unchanged.

        Args:
            destination: The complete path the entry moves to, not a directory to move into.
        """
        # The destination as a Path: replace and the new location both take it as given.
        destination = Path(destination)
        self.path.replace(destination)
        self.path = destination
        return self

    def copy_to(self, destination: Path) -> FileSystemEntry:
        """Copy what is at the path to the destination, and answer a new entry there.

        Delegates to ``shutil.copyfile`` when called and promises nothing beyond it: a
        symbolic link is followed, a file at the destination is overwritten, no directory
        is created, and it raises what ``shutil.copyfile`` raises. This entry and its path
        are unchanged. The answer is a plain FileSystemEntry at the destination, never an
        instance of this entry's own class.

        Args:
            destination: The complete path of the copy, not a directory to copy into.
        """
        # The destination as a Path: copyfile and the new entry both take it as given.
        destination = Path(destination)
        shutil.copyfile(self.path, destination)
        return FileSystemEntry(destination)

    def delete(self) -> None:
        """Delete what is at the path, and keep the path.

        Delegates to ``Path.unlink`` when called and promises nothing beyond it: a symbolic
        link is removed, not its target, and it raises what ``Path.unlink`` raises, such as
        FileNotFoundError for a path with nothing at it. The path is retained whether it
        succeeds or raises.
        """
        self.path.unlink()


class File(FileSystemEntry):
    """One physical file.

    **A GOVERNED FILE CARRIES ITS IDENTITY** -- ``file_manifest_id``, the
    ``file_mutation_id`` of the state it was built from, ``classification`` and
    ``base_path`` -- as ``ManifestSource.data_file()`` supplies them. All four
    are None for a file nothing governs. They are facts handed in, never
    looked up: which state a file is opened at is the caller's selection.

    A File reads its own text and bytes (FS8, #3139), as it writes its text.
    """

    def __init__(
        self,
        path: Path,
        *,
        encoding: str = DEFAULT_ENCODING,
        file_manifest_id: int | None = None,
        file_mutation_id: int | None = None,
        classification: Mapping[str, Any] | None = None,
        base_path: str | None = None,
        inbox: str | None = None,
        original_path: str | None = None,
        original_mutation_id: int | None = None,
        record_type: str | None = None,
        conversion: Mapping[str, Any] | None = None,
        data_profile_key: str | None = None,
        **settings: Any,
    ) -> None:
        """Hold the file, its format settings and, when governed, its identity.

        Args:
            path: The file.
            encoding: How to decode it. The loader's existing default.
            file_manifest_id: The governed file this is, or None for a file
                nothing governs.
            file_mutation_id: The governed state this object was built from --
                the mutation the caller selected, never one worked out here.
            classification: What the governed file was classified as, at that
                state.
            base_path: Where the governed file's lifecycle is rooted, at that
                state.
            inbox: The directory containing the ORIGINAL file as inventoried
                (backlog 624). Where its kickouts go: <inbox>/kickouts.
            original_path: Where the ORIGINAL file physically is now -- what a
                failure moves to kickouts, which may not be this file (a
                sanitized copy's original is the delivered file).
            original_mutation_id: The original's current governed state; None
                for a file nothing governs.
            record_type: What the selected state's mutation records (backlog
                630) -- a fact of THAT state, so a rebuilt file states its own.
            conversion: The conversion that produced the selected state, where
                one did; a fact of that state.
            data_profile_key: The governed file's profile group, as its
                classification named it -- the manifest's, so it carries over.
            settings: Format-specific settings a subclass declares -- delimiter,
                sheet, field widths. Held rather than interpreted here, so a
                file rebuilt at a new path keeps them.
        """
        # FileSystemEntry holds the path (FS1, #3121).
        super().__init__(path)
        self.encoding = encoding
        self.file_manifest_id = file_manifest_id
        self.file_mutation_id = file_mutation_id
        self.classification = (
            dict(classification) if classification is not None else None
        )
        self.base_path = base_path
        self.inbox = inbox
        self.original_path = original_path
        self.original_mutation_id = original_mutation_id
        self.record_type = record_type
        self.conversion = dict(conversion) if conversion is not None else None
        self.data_profile_key = data_profile_key
        self.settings = settings
        # The format ``for_path`` resolved this file as; None when it was
        # constructed directly, and then ``format`` resolves it the same way.
        self._format: str | None = None
        # The registered token ``for_path`` resolved this file as; "" otherwise.
        self._file_type = ""
        self._editing = False
        self._working_text: str | None = None
        self._original_bytes: bytes | None = None
        self._editing_limit = 0
        # Allow LLM (#1647): governed LLM access to this file only; off until the human enables it.
        self._allow_llm = False
        self._location: dict[str, int] | None = None
        self._focus_revision = 0
        # ONE ACT AT A TIME (#1371), as Source and DatabaseQuery hold it: every read or
        # change of the working text, consent and editing state is taken under this,
        # whoever asks -- the reader or the AI -- and a host takes it (``act``) around
        # an operation and the snapshot it publishes, so the snapshot is that state.
        self._acting = threading.RLock()

    @property
    def location(self) -> dict[str, int] | None:
        """The position this File was asked to show, independent of its content."""
        return dict(self._location) if self._location is not None else None

    def focus(self, *, line: int) -> None:
        """Show this one-based source line. Repeated navigation is a new focus."""
        if isinstance(line, bool) or not isinstance(line, int) or line < 1:
            raise AppError("File focus requires a positive source line.")
        self._focus_revision += 1
        self._location = {"line": line, "revision": self._focus_revision}

    # -- what kind of file ------------------------------------------------------

    @classmethod
    def for_path(cls, path: Path | str, *, file_type: str = "", **facts: Any) -> File:
        """The File this path is: the format's subclass within this class, or a plain File.

        THE ONE CONSTRUCTION AND TYPE-RESOLUTION PATH. A declared ``file_type``
        wins; where none is declared the suffix decides, because a caller
        naming one file has already said what it is by naming it. A file whose
        type names no registered format is a plain File -- it can still be
        inventoried, moved, kicked out and governed.

        Resolution is scoped by the class asked (FS9, #1152). Asked of File
        itself this is discovery, and the resolved class has the last word
        (``_discovered_as``): an existing JSON file is read once to tell a
        table from a document. Asked of a subclass, the file is never opened.
        The answer carries the registered token it resolved as its file_type.

        Args:
            path: The file.
            file_type: The declared format token, where configuration declares one.
            facts: The File facts -- encoding, the governed identity and the
                format settings -- passed to the subclass untouched.
        """
        _discover()
        source = Path(path)
        token = (file_type or File.type_for_suffix(source.suffix)).strip().upper()
        registry = cls.formats()
        subtype = registry.get(token, File)
        if cls is File:
            subtype = subtype._discovered_as(source, facts.get("encoding", DEFAULT_ENCODING))
        resolved = subtype(source, **facts)
        resolved._format = File._format_of(token, source.suffix)
        resolved._file_type = token if token in registry else ""
        return resolved

    @classmethod
    def _discovered_as(cls, path: Path, encoding: str) -> type[File]:
        """The class discovery answers for a path that resolved to this one: this one.

        A format whose content decides what the file is overrides it. Asked only
        by ``File.for_path``, never by a constructor or by a caller that named its
        hierarchy.
        """
        return cls

    @classmethod
    def file(cls, rows: Any, **settings: Any) -> File:
        """The governed File for one governed file's rows, at their working path.

        **The declared layout WINS over the suffix**, exactly as a configured
        load's declared ``file_type`` does -- ``ConfiguredLoad.data_file_for``
        is the same shape, and for the same reason: the estate has already said
        what this file is, so nothing guesses from a name. Built through
        ``cls.for_path``, so ``DataFile.file`` resolves through
        ``DataFile.for_path`` and refuses a file with no record semantics.

        Args:
            rows: One governed file's rows, as ``FileManifest.get_for_operation``
                answers them; the file-level values repeat on every row.
            settings: Format-specific settings for the subtype, passed through
                untouched.

        Returns:
            The registered subtype for this file's format.

        Raises:
            DataStructureError: Where the context resolved no path. A file
                object over an unknown path could only fail later and somewhere
                less informative.
        """
        from rey_lib.data.errors import DataStructureError  # noqa: PLC0415

        first = rows[0]
        file_manifest_id = int(first["file_manifest_id"])
        path = first["path"]
        layout = first["layout"]
        file_facts = {name: first[name] for name in _FILE_FACTS if name in first}
        if not path:
            raise DataStructureError(
                f"ManifestSource: manifest {file_manifest_id} resolved no "
                f"working path, so there is no file to open."
            )
        # NO READ HAPPENS HERE. A DataFile is built over a path; opening it is
        # the caller's, which is what keeps this object out of the filesystem.
        #
        # THE GOVERNED IDENTITY OF EXACTLY THIS STATE: the mutation these rows
        # were selected at, and the classification and base_path they carry.
        # Which state that is was the caller's selection, made before this.
        manifest_path = file_facts.get("manifest_path")
        return cls.for_path(
            Path(path), file_type=layout or "",
            file_manifest_id=file_manifest_id,
            file_mutation_id=int(first["file_mutation_id"]),
            classification=file_facts.get("classification"),
            base_path=file_facts.get("base_path"),
            # The original file's facts (backlog 624), from the same rows.
            inbox=str(Path(manifest_path).parent) if manifest_path else None,
            original_path=file_facts.get("original_path"),
            original_mutation_id=file_facts.get("original_mutation_id"),
            # What the selected state is, and the file's profile group
            # (backlog 630): the facts kinds used to read off a template row.
            record_type=file_facts.get("record_type"),
            conversion=file_facts.get("conversion"),
            data_profile_key=file_facts.get("manifest_data_profile_key"),
            **settings,
        )

    @staticmethod
    def type_for_suffix(suffix: str) -> str:
        """The file_type a suffix names, or "" when it names none.

        Args:
            suffix: A filename suffix, with or without its dot, any case.

        Returns:
            A registered format token, or an empty string. Empty is an answer
            -- "this suffix says nothing" -- and callers refuse on it rather
            than guessing a default.
        """
        key = str(suffix or "").strip().lower()
        if key and not key.startswith("."):
            key = f".{key}"
        return _SUFFIX_FILE_TYPES.get(key, "")

    @classmethod
    def formats(cls) -> dict[str, type[File]]:
        """The registered format tokens whose subclass is this class or below it.

        ``File.formats()`` is every recognised format; ``DataFile.formats()``
        only those with record semantics -- one registry, asked by its class.
        """
        _discover()
        return {token: subtype for token, subtype in _FORMATS.items() if issubclass(subtype, cls)}

    @property
    def file_type(self) -> str:
        """The registered token ``for_path`` resolved this file as.

        Empty for an unregistered type and for a File constructed directly. A
        subclass with semantics of its own answers its own.
        """
        return self._file_type

    @property
    def format(self) -> str:
        """The format this file is identified as (#1215), in lower case.

        A fact about the file, whether or not a registered subclass implements
        that format: a registered token is its format, named by its suffix
        (DELIMITED_HEADER is csv, NDJSON is jsonl, PYTHON is py); otherwise a
        suffix that names an established format (sql, md, log, ts) answers. Empty when nothing
        identifies the format. Distinct from ``file_type``, which stays the
        token a registered File subclass claims.
        """
        if self._format is not None:
            return self._format
        return File._format_of(self.file_type.strip().upper(), self.path.suffix)

    @staticmethod
    def _format_of(token: str, suffix: str) -> str:
        """The format a resolved token, else the suffix, identifies; "" for none.

        Args:
            token: The format token resolution settled on, upper case; "" for none.
            suffix: The file's suffix, with or without its dot, any case.
        """
        _discover()
        if token in _FORMATS:
            return _TOKEN_FORMATS.get(token, token.lower())
        key = str(suffix or "").strip().lower()
        if key and not key.startswith("."):
            key = f".{key}"
        return _SUFFIX_FORMATS.get(key, "")

    # -- what every file has ----------------------------------------------------

    def governed_facts(self) -> dict[str, Any]:
        """This file's governed facts, as ``File.for_path`` takes them.

        For building the File an operation leaves behind: the same governed
        file at a new path and state, so a caller passes these and states only
        the new ``file_mutation_id``. One list, so a new fact is carried by
        every rebuild rather than by the ones somebody remembered.
        """
        return {
            "file_manifest_id": self.file_manifest_id,
            "file_mutation_id": self.file_mutation_id,
            "classification": self.classification,
            "base_path": self.base_path,
            "inbox": self.inbox,
            "original_path": self.original_path,
            "original_mutation_id": self.original_mutation_id,
            "data_profile_key": self.data_profile_key,
        }

    def template_context(self) -> dict[str, Any]:
        """The fields a configured template or source field may name, from this
        file's own facts (backlog 630).

        ``<file_name>`` and ``<base_name>`` are the WORKING names -- this
        path's last segment, and that without its last extension, by the rule
        the selectors applied (not ``Path.stem``, which keeps a leading-dot
        name whole). ``<base_path>`` and ``<classification.*>`` are the
        governed classification at this state.
        """
        path = str(self.path)
        file_name = re.sub(r"^.*/", "", path)
        return {
            "file_manifest_id": self.file_manifest_id,
            "file_mutation_id": self.file_mutation_id,
            "path": path,
            "file_name": file_name,
            "base_name": re.sub(r"\.[^.]*$", "", file_name),
            "base_path": self.base_path,
            "classification": self.classification,
            "record_type": self.record_type,
            "conversion": self.conversion,
        }

    def act(self) -> Any:
        """The lock one act is taken under: an operation, and the snapshot answering it."""
        return self._acting

    def content(self, max_bytes: int) -> Content:
        """This file's Content, for LOOKING AT, bounded and display-safe (#1220).

        Every File produces Content. Reading, bounding, the language and whether
        it may be shown at all are this File's own;
        a refused file's Content carries no text and says why. The bounded
        read is the primitive IO's.

        Args:
            max_bytes: How much of the file at most.

        Returns:
            The Content: the file's name, its bounded text, the language that
            text is in, its file-owned HTML when applicable, whether it was
            truncated, and its refusal when it may not be shown.
        """
        with self._acting:
            if self._working_text is not None:
                encoded = self._working_text.encode(self.encoding)
                text = encoded[:max_bytes].decode(self.encoding, errors="ignore")
                language = self.language(self._working_text)
                truncated = len(encoded) > max_bytes
            else:
                refused = self.display_refusal()
                if not refused:
                    preview = bounded_text_preview(self.path, max_bytes, encoding=self.encoding)
                    text = preview["content"]
                    refused = self.display_refusal(
                        text.encode(self.encoding, "ignore"),
                    )
                if refused:
                    return Content(name=self.path.name, text="", language=self.language(),
                                   refusal=refused)
                language = self.language(text)
                truncated = preview["truncated"]
            return Content(
                name=self.path.name,
                text=text,
                language=language,
                html=text if self.format == "html" else "",
                truncated=truncated,
            )

    def resource(self, reference: str, *, paths: Any, root: str,
                 relative_path: str) -> str:
        """Read a relative image beneath this document's authorized directory.

        The host supplies its retained opening identity and PathResolver. The
        requester supplies only a URL reference. Both the configured document
        identity and the resource's real path are authorized, so traversal and
        symlinks cannot escape the document directory or installation roots.
        Image bytes travel as a data URI over the existing JSON transport;
        they are never inserted into the persisted Markdown.
        """
        if not isinstance(reference, str) or not reference.strip():
            raise AppError("An image resource requires a relative reference.")
        location = urlsplit(reference)
        image_path = Path(unquote(location.path))
        if location.scheme or location.netloc or image_path.is_absolute() or image_path.anchor:
            raise AppError("An image resource must be relative to its document.")
        document = paths.authorize_configured_file(root, relative_path)
        if document != self.path.resolve():
            raise AppError("The resource context does not identify this document.")
        path = paths.authorize_configured_file(str(document.parent), str(image_path))
        image = File.for_path(path)
        refusal = image.display_refusal()
        if refusal:
            raise AppError(refusal)
        media_type, _encoding = mimetypes.guess_type(path.name)
        if media_type is None or not media_type.startswith("image/"):
            raise AppError("The referenced resource is not an image.")
        content = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{media_type};base64,{content}"

    def editing_projection(self, max_bytes: int) -> dict[str, Any]:
        """Declare text editing only for a complete, display-safe current file."""
        with self._acting:
            shown = self.content(max_bytes)
            actions = []
            if not shown.refusal and not shown.truncated:
                actions.append({"role": {"act": "toggle", "on": "file_edit"},
                                "command": {"command": "set_file_editing", "enabled": not self._editing}})
                if self._editing:
                    actions.append({"role": {"act": "edit", "on": "file_edit", "field": "text"},
                                    "command": {"command": "edit_file_text"},
                                    "inputs": {"text": ["text"]}})
                if self._working_text is not None and self._original_bytes is not None:
                    if self._working_text != self._original_bytes.decode(self.encoding):
                        actions.append({"role": {"act": "save", "on": "file_edit"},
                                        "command": {"command": "save_file_text"}})
            return {"enabled": self._editing, "actions": actions}

    def set_editing(self, enabled: bool, max_bytes: int) -> None:
        """Toggle editing without writing; keep unsaved text when locked again."""
        with self._acting:
            if not isinstance(enabled, bool):
                raise AppError("File editing requires a boolean.")
            if enabled:
                if not self.editing_projection(max_bytes)["actions"]:
                    raise AppError("This file is not available for complete text editing.")
                if self._working_text is None:
                    original = self.read_bytes()
                    if len(original) > max_bytes or self.display_refusal(original):
                        raise AppError("This file is not available for complete text editing.")
                    self._working_text = original.decode(self.encoding)
                    self._original_bytes = original
                self._editing_limit = max_bytes
            self._editing = enabled

    def allow_llm_projection(self) -> dict[str, Any]:
        """Declare the Allow LLM toggle and whether governed LLM access is enabled (#1647)."""
        with self._acting:
            return {"enabled": self._allow_llm,
                    "actions": [{"role": {"act": "toggle", "on": "file_allow_llm"},
                                 "command": {"command": "set_file_allow_llm",
                                             "enabled": not self._allow_llm}}]}

    def set_allow_llm(self, enabled: bool) -> None:
        """Enable or revoke governed LLM access to this file alone (#1647)."""
        with self._acting:
            if not isinstance(enabled, bool):
                raise AppError("Allow LLM requires a boolean.")
            self._allow_llm = enabled

    def require_allow_llm(self) -> None:
        """Refuse governed LLM access unless Allow LLM is enabled for this file (#1647).

        Raises:
            AppError: When Allow LLM is off for this file.
        """
        with self._acting:
            if not self._allow_llm:
                raise AppError(f"Allow LLM is off for '{self.path.name}'; the LLM may not access it.")

    def edit_text(self, text: str) -> None:
        """Change this live object's working text. Only Save writes the file."""
        with self._acting:
            if not self._editing or self._original_bytes is None:
                raise AppError("Enable file editing before changing its text.")
            if not isinstance(text, str):
                raise AppError("File text must be a string.")
            if len(text.encode(self.encoding)) > self._editing_limit or self.display_refusal(text.encode(self.encoding)):
                raise AppError("The edited text exceeds the safe text editing bound.")
            self._working_text = text

    def save_text(self) -> None:
        """Save working text through this same File, refusing an external change."""
        with self._acting:
            if self._working_text is None or self._original_bytes is None:
                raise AppError("This file has no text edit to save.")
            if self.display_refusal(self._working_text.encode(self.encoding)):
                raise AppError("This file is not available for text saving.")
            if len(self._working_text.encode(self.encoding)) > self._editing_limit:
                raise AppError("The edited text exceeds the safe text editing bound.")
            if self.read_bytes() != self._original_bytes:
                raise AppError("The file changed outside this editor; reopen it before saving.")
            encoding = self.encoding
            if encoding.lower().replace("_", "-") == "utf-8-sig" and not self._original_bytes.startswith(b"\xef\xbb\xbf"):
                encoding = "utf-8"
            primitive_file_io.write_bytes(self.path, self._working_text.encode(encoding))
            self._original_bytes = self.read_bytes()
            self._working_text = self._original_bytes.decode(self.encoding)

    def language(self, content: str | None = None) -> str:
        """The language this file is written in (#1129): what highlighting and
        default linting act on.

        This File's own answer, from what it is -- its name, then its text where
        the name says nothing -- so a consumer is told and never derives it.
        Always one of the approved abstract languages.

        Args:
            content: The text already read, where the name alone may not say.
        """
        return classify_text_language(self.path, content=content)

    def read_text(self, *, errors: str = "strict") -> str:
        """Read this file's content as text, in this File's encoding.

        Delegates to ``Path.read_text`` when called: a symbolic link is followed, newlines
        are translated, nothing is cached, and what ``Path.read_text`` raises is raised. It
        authorizes, bounds and records nothing; whether the text may be shown, and recording
        the read as a run operation, are the caller's.

        Args:
            errors: How bytes that do not decode are handled, as ``Path.read_text`` takes it.

        Returns:
            The whole text.
        """
        return self.path.read_text(encoding=self.encoding, errors=errors)

    def read_bytes(self) -> bytes:
        """Read this file's exact bytes.

        Delegates to ``Path.read_bytes`` when called: a symbolic link is followed, nothing
        is cached, and what ``Path.read_bytes`` raises is raised. It authorizes, bounds and
        records nothing; those stay with the caller.

        Returns:
            The whole content.
        """
        return self.path.read_bytes()

    def write_text(self, text: str) -> Path:
        """Replace this file's content with ``text`` (#1133).

        Ordinary text, written as UTF-8 in place, its parent directory made
        where missing. Structured content is a DataFile's ``write``; recording
        the write as a run operation is the caller's, through rey_lib.logs.

        Args:
            text: The file's new content.

        Returns:
            The path written.
        """
        return primitive_file_io.write_text(self.path, text)

    def display_refusal(self, content: bytes | None = None) -> str:
        """Why this file must not be shown as text, or empty when it may be (#1133).

        The file's own representation safety, the one rule there is: a
        secret-like name is refused by name, and binary content once its
        leading bytes are known. Whether a caller may reach the path at all is
        not this -- that is the installation's PathResolver.

        Args:
            content: Leading bytes of the file when already read. Binary
                detection is skipped when none are given.

        Returns:
            The refusal message, or an empty string when the text may be shown.
        """
        lowered = self.path.name.lower()
        for pattern in SECRET_NAME_PATTERNS:
            if fnmatch(lowered, pattern.lower()):
                return "Sensitive file preview is blocked."
        if content is not None and b"\x00" in content[:4096]:
            return "Binary file preview is not supported."
        return ""


# The recognised formats with no records and no class of their own.
file_format("PYTHON", "YAML", "TEXT")(File)


class Directory(FileSystemEntry):
    """Concrete class (#3118; FS4, #3135): a directory, the entry that holds other entries.

    It inherits its path and repr from FileSystemEntry (FS1, #3121) and owns creating the
    directory at its path and listing what that directory holds (FS5, #3136).
    """

    def create(self) -> None:
        """Make the directory at the path, with its missing parents.

        Delegates to ``Path.mkdir`` when called: a symbolic link to a directory is followed,
        a directory already there is accepted and left as it is, and what ``Path.mkdir``
        raises is raised, such as FileExistsError where the path is a file. It authorizes and
        records nothing: when to create, and whether the caller may, stay with the caller.
        """
        self.path.mkdir(parents=True, exist_ok=True)

    def children(self, *, order_by: str = "name") -> list[Path]:
        """List the immediate non-hidden entries of the directory, ordered.

        One level only; no child is traversed. Directories come before files. ``name``
        orders by case-insensitive name; ``modified_desc`` orders newest modification time
        first, with names breaking ties. Hidden entries are those ``is_hidden_path`` names.
        It authorizes and records nothing; presenting a failure stays with the caller.

        Args:
            order_by: ``name`` or ``modified_desc``.

        Returns:
            The paths. Empty when the path does not exist or is not a directory.

        Raises:
            ValueError: ``order_by`` is neither order, whatever is at the path.
            OSError: An existing directory cannot be read.
        """
        if order_by not in ("name", "modified_desc"):
            raise ValueError("Folder order must be name or modified_desc.")
        if not self.is_dir():
            return []

        return sorted(
            (item for item in self.path.iterdir() if not is_hidden_path(item, self.path)),
            key=(lambda item: (item.is_file(), -item.stat().st_mtime_ns,
                               item.name.lower(), item.name)) if order_by == "modified_desc"
            else (lambda item: (item.is_file(), item.name.lower())),
        )

    def files(
        self,
        patterns: str | Iterable[str] = "*",
        *,
        recursive: bool = False,
        include_hidden: bool = False,
    ) -> list[Path]:
        """List the files beneath the directory that match any of the glob patterns.

        Each pattern is used as given: no ``{token}`` is expanded. Only files are listed, a
        link to a file among them, each path once however many patterns match it. A file
        that ``is_hidden_path`` names, relative to this directory, is left out unless asked
        for. It authorizes and records nothing; a missing folder to report stays with the
        caller.

        Args:
            patterns: One glob pattern, or several.
            recursive: Match beneath every level rather than this one.
            include_hidden: Keep hidden files and files under hidden directories.

        Returns:
            The matching paths, sorted. Empty when nothing matches.
        """
        wanted = [patterns] if isinstance(patterns, str) else patterns
        matches: dict[str, Path] = {}
        for pattern in wanted:
            iterator = self.path.rglob(pattern) if recursive else self.path.glob(pattern)
            for found in iterator:
                if found.is_file() and (include_hidden or not is_hidden_path(found, self.path)):
                    matches[str(found)] = found
        return sorted(matches.values())


class SymbolicLink(FileSystemEntry):
    """Concrete shell (#3118): a symbolic link, the entry that names another location.

    It inherits its path and repr from FileSystemEntry (FS1, #3121) and states nothing of
    its own yet.
    """


class FileSystem(FileSystemObject):
    """Concrete shell (#3118): a file system, the structure that holds entries.

    It states no identity, property or behaviour yet.
    """


class Volume(FileSystemObject):
    """Concrete shell (#3118): a volume, the storage a file system is mounted from.

    It states no identity, property or behaviour yet.
    """


class FileSystemWatcher:
    """Concrete shell (#3118): an observer of changes beneath a location.

    Independent of the FileSystemObject hierarchy. It states no identity, property or
    behaviour yet.
    """


class FileSystemEvent:
    """Concrete shell (#3118): one observed change to a file system entry.

    Independent of the FileSystemObject hierarchy. It states no identity, property or
    behaviour yet.
    """
