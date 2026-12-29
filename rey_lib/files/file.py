"""A physical file and what kind of file it is (#1133).

``File`` is the root of the file domain. Every physical file is a File: it has
a path and an encoding, carries its governed identity when something governs
it, is shown as bounded, display-safe Content, and can be edited, kicked out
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
"""

from __future__ import annotations

import base64
import importlib
import mimetypes
import os
import pkgutil
import re
import threading

from contextlib import contextmanager
from fnmatch import fnmatch
from functools import wraps
from pathlib import Path
from types import FunctionType
from typing import Any, Callable, Final, Iterator, Mapping
from urllib.parse import unquote, urlsplit

from rey_lib.errors.error_utils import AppError
from rey_lib.content import Content
from rey_lib.files import primitive_file_io
from rey_lib.files.file_utils import bounded_text_preview
from rey_lib.requester import AccessRefused, Requester
from rey_lib.viewers.language import classify_text_language

__all__ = [
    "DEFAULT_ENCODING", "File", "SECRET_NAME_PATTERNS", "file_format",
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


#: The operations that expose or change a file's contents, by name. A format that defines
#: one has it governed as its class is made (``File.__init_subclass__``).
_CONTENT_OPERATIONS: Final[tuple[str, ...]] = (
    "read", "read_validated", "validate", "sample", "record_shape", "source_structure",
    "read_jsonl_records", "write", "append",
)

#: Those that change the file.
_WRITING_OPERATIONS: Final[tuple[str, ...]] = ("write", "append")


def writes_the_authorized_file(operation: Callable[..., Any]) -> Callable[..., Any]:
    """Declare that a format writes through ``File._authorized_target``.

    A writer that does not say so opens the path itself, so only a requester who is
    not restricted may use it.
    """
    operation._writes_the_authorized_file = True
    return operation


def _governed(operation: Callable[..., Any]) -> Callable[..., Any]:
    """One format's content operation, authorized by the File it is asked of (#3283)."""
    @wraps(operation)
    def governed(self: File, *args: Any, **kwargs: Any) -> Any:
        bound = getattr(operation, "_writes_the_authorized_file", False)
        with self._access(operation.__name__, bound=bound):
            return operation(self, *args, **kwargs)

    return governed


class File:
    """One physical file.

    **A GOVERNED FILE CARRIES ITS IDENTITY** -- ``file_manifest_id``, the
    ``file_mutation_id`` of the state it was built from, ``classification`` and
    ``base_path`` -- as ``ManifestSource.data_file()`` supplies them. All four
    are None for a file nothing governs. They are facts handed in, never
    looked up: which state a file is opened at is the caller's selection.

    **IT ENFORCES ACCESS TO ITSELF** (#3283). Who asks is the process's trusted
    ``Requester``, never something a caller hands in. A File that requester may not
    reach is not constructed -- whichever route, format or rebuild made it -- and each
    operation in ``_CONTENT_OPERATIONS``, on this class or any format's, is authorized
    and recorded again as it happens. A caller has no check to remember. ``path`` is a
    fact, not an authorization: code that opens it without this object is outside it.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Govern the content operations this format defines, so no format can omit it."""
        super().__init_subclass__(**kwargs)
        for name in _CONTENT_OPERATIONS:
            defined = cls.__dict__.get(name)
            if isinstance(defined, FunctionType):
                setattr(cls, name, _governed(defined))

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
        opening_identity: Mapping[str, Any] | None = None,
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
            opening_identity: The identity a host was asked to open (its kind and
                identity values), held as given. Separate from the path and from
                the governed identity, and derived from neither.
            settings: Format-specific settings a subclass declares -- delimiter,
                sheet, field widths. Held rather than interpreted here, so a
                file rebuilt at a new path keeps them.
        """
        # The location as given: not resolved here, and it need not exist. Whoever asks
        # must be able to reach it (#3283), or there is no File.
        self.path = Path(path)
        Requester.current().require(self.path, "open")
        # The operations already recorded: one record each, not one per redraw.
        self._recorded: set[str] = set()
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
        self._opening_identity = (
            dict(opening_identity) if opening_identity is not None else None
        )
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

    def __repr__(self) -> str:
        """Name the kind of file and the file, for a failure that has to be read."""
        return f"{type(self).__name__}({self.path.name!r})"

    # -- who may do this ---------------------------------------------------------

    @contextmanager
    def _access(self, operation: str, *, bound: bool = False) -> Iterator[None]:
        """Authorize and record one content operation, and again once it has been done.

        A writer that opens the path itself would write wherever a link swapped under it
        led, so a restricted requester may use only a writer ``bound`` to the authorized
        file. A path that leads somewhere else by the end is refused too, and what was
        read is not answered.

        Raises:
            AccessRefused: When the requester may not reach this file.
        """
        requester = Requester.current()
        requester.require(self.path, operation)
        if operation in _WRITING_OPERATIONS and not bound:
            requester.require_person(self.path, operation)
        authorized = self.path.resolve() if requester.restricted else None
        if operation not in self._recorded:
            self._recorded.add(operation)
            requester.record(self.path, operation)
        yield
        if authorized is not None and self.path.resolve() != authorized:
            requester.record(self.path, operation, allowed=False)
            raise AccessRefused("The file changed while it was being used.")

    def _person_only(self, operation: str) -> None:
        """Refuse ``operation`` unless a person asks: consent and editing are a person's.

        Raises:
            AccessRefused: When the requester is not a person.
        """
        requester = Requester.current()
        requester.require_person(self.path, operation)
        requester.record(self.path, operation)

    def _authorized_content(self) -> bytes | None:
        """What a format's reader parses in place of the path, for a restricted requester.

        A reader that opened the path could open another file than the one authorized, and
        a path swapped and then put back passes the check made afterwards. So the reader is
        handed the bytes read from the authorized file. None for anyone else, whose reader
        streams the path.

        Raises:
            AccessRefused: When what was opened is not the authorized file.
        """
        return self._bytes() if Requester.current().restricted else None

    @contextmanager
    def _authorized_target(self, operation: str) -> Iterator[Path]:
        """The path a format's writer writes to, for ``write`` or ``append``.

        For a restricted requester that is a private staging path. What the writer leaves
        there is then put into the authorized folder, opened without following a link,
        so a link swapped under ``self.path`` receives nothing. Anyone else writes the
        path itself.

        Raises:
            AccessRefused: When the requester may not reach the file, or it changed.
        """
        requester = Requester.current()
        if not requester.restricted:
            yield self.path
            return
        target = self.path.resolve()
        requester.require(target, operation)
        with primitive_file_io.private_staging() as folder:
            staged = Path(folder) / target.name
            yield staged
            data = staged.read_bytes()
        put = (primitive_file_io.append_in_directory if operation == "append"
               else primitive_file_io.replace_in_directory)
        try:
            directory = primitive_file_io.open_directory(target.parent)
            try:
                put(directory, target.name, data)
            finally:
                os.close(directory)
        except OSError as failure:
            if target.resolve() == target:
                raise
            requester.record(self.path, operation, allowed=False)
            raise AccessRefused("The file changed while it was being written.") from failure

    def _bytes(self) -> bytes:
        """The whole file, read from the very file that was authorized.

        The open file is compared with where the path leads after it was opened, so a
        symlink swapped between the check and the open is refused, not read.

        Raises:
            AccessRefused: When what was opened is not the authorized file.
        """
        requester = Requester.current()
        with self.path.open("rb") as opened:
            if requester.restricted:
                location = self.path.resolve()
                requester.require(location, "read")
                if not os.path.samestat(os.fstat(opened.fileno()),
                                        location.stat(follow_symlinks=False)):
                    requester.record(self.path, "read", allowed=False)
                    raise AccessRefused("The file changed while it was being opened.")
            return opened.read()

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
        load's declared ``file_type`` does, and for the same reason: the estate
        has already said what this file is, so nothing guesses from a name.
        Built through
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

        What ``restated``, ``derived`` and ``original_file`` carry into the File
        an operation leaves behind. One list, so a new fact is carried by every
        rebuild rather than by the ones somebody remembered.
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

    # -- the file an operation leaves behind -------------------------------------
    #
    # None of these carries the facts of the old state (record_type, conversion),
    # the opening identity, which names the old path or state, or anything live:
    # working text, editing, consent, focus and the act lock start fresh.

    def restated(self, path: Path | None = None, **changed: Any) -> File:
        """This same file, at a new path or state.

        It is not opened and its type is not resolved again: class, declared
        type, encoding and format settings are kept, and the format is read from
        that type and the new suffix. Where a path is given and this file is its
        own original, the original moves with it. A new classification clears the
        profile key unless one is named with it.

        Args:
            path: Where the file now is; None where it has not moved.
            changed: The governed facts that differ, by ``governed_facts`` name.

        Raises:
            TypeError: For any other name, which construction would silently
                take as a format setting.
        """
        facts = self.governed_facts()
        unknown = sorted(set(changed) - set(facts))
        if unknown:
            raise TypeError(f"restated() takes only governed facts, not {', '.join(unknown)}.")
        if path is not None and (
            self.original_path is None
            or Path(self.original_path).expanduser().resolve()
            == self.path.expanduser().resolve()
        ):
            facts["original_path"] = str(path)
            facts["original_mutation_id"] = changed.get(
                "file_mutation_id", self.file_mutation_id)
        if changed.get("classification", self.classification) != self.classification:
            facts["data_profile_key"] = None
        facts.update(changed)
        made = type(self)(
            self.path if path is None else path,
            encoding=self.encoding, **facts, **self.settings,
        )
        made._file_type = self._file_type
        if self._format is not None:
            made._format = File._format_of(self._file_type, made.path.suffix)
        return made

    def derived(self, path: Path | str, *, file_mutation_id: int,
                file_type: str = "") -> File:
        """A different physical file produced from this one, at its own mutation.

        It is resolved as any file is, so this file's encoding and settings,
        which belong to its format, are not carried. It is the same governed
        file: its identity, classification, base path and original are kept.

        Args:
            path: The produced file.
            file_mutation_id: The state that recorded it.
            file_type: Its declared format token, where the producer knows it.
        """
        return File.for_path(path, file_type=file_type, **{
            **self.governed_facts(), "file_mutation_id": file_mutation_id,
        })

    def original_file(self) -> File:
        """The original this file came from, where it is now.

        A file with no separate original is its own, at its own mutation.
        """
        original_path = self.original_path or str(self.path)
        return File.for_path(original_path, **{
            **self.governed_facts(),
            "file_mutation_id": (self.original_mutation_id if self.original_path
                                 else self.file_mutation_id),
            "original_path": original_path,
        })

    def subject_reference(self) -> dict[str, Any] | None:
        """The identity this file was opened by, or None where it was opened by none."""
        identity = self._opening_identity
        return dict(identity) if identity is not None else None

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
        with self._acting, self._access("display"):
            if self._working_text is not None:
                encoded = self._working_text.encode(self.encoding)
                text = encoded[:max_bytes].decode(self.encoding, errors="ignore")
                language = self.language(self._working_text)
                truncated = len(encoded) > max_bytes
            else:
                refused = self.display_refusal()
                if not refused:
                    preview = bounded_text_preview(self.path, max_bytes, encoding=self.encoding,
                                                   data=self._bytes())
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

    def resource(self, reference: str, *, paths: Any) -> str:
        """Read a relative image beneath this document's authorized directory.

        The document is the configured identity this File was opened by; the host
        supplies its PathResolver. The requester supplies only a URL reference.
        Both the configured document
        identity and the resource's real path are authorized, so traversal and
        symlinks cannot escape the document directory or installation roots.
        Image bytes travel as a data URI over the existing JSON transport;
        they are never inserted into the persisted Markdown.
        """
        identity = self.subject_reference() or {}
        root, relative_path = identity.get("root"), identity.get("relative_path")
        if root is None or relative_path is None:
            raise AppError("This File has no configured resource root.")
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
        with image._access("resource"):
            content = base64.b64encode(image._bytes()).decode("ascii")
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
            self._person_only("set_editing")
            if enabled:
                if not self.editing_projection(max_bytes)["actions"]:
                    raise AppError("This file is not available for complete text editing.")
                if self._working_text is None:
                    original = self._bytes()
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
            self._person_only("set_allow_llm")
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
            self._person_only("edit_text")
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
            self._person_only("save_text")
            if self._working_text is None or self._original_bytes is None:
                raise AppError("This file has no text edit to save.")
            if self.display_refusal(self._working_text.encode(self.encoding)):
                raise AppError("This file is not available for text saving.")
            if len(self._working_text.encode(self.encoding)) > self._editing_limit:
                raise AppError("The edited text exceeds the safe text editing bound.")
            if self.path.read_bytes() != self._original_bytes:
                raise AppError("The file changed outside this editor; reopen it before saving.")
            encoding = self.encoding
            if encoding.lower().replace("_", "-") == "utf-8-sig" and not self._original_bytes.startswith(b"\xef\xbb\xbf"):
                encoding = "utf-8"
            primitive_file_io.write_bytes(self.path, self._working_text.encode(encoding))
            self._original_bytes = self.path.read_bytes()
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
