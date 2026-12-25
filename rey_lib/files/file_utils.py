"""
Generic file I/O utilities.

Output path construction, file listing and the file-operation state log.
Reading and writing a file are the file's own (#1133: File.write_text, and each
DataFile reads and writes its format). This module never imports application-specific modules.

Public API
----------
input_files(folder, pattern)
    Return sorted list of files matching a glob pattern.
move_file(src, dest_dir)
    Move a file to a destination directory, creating dest_dir if needed.    
"""

from __future__ import annotations

from fnmatch import fnmatch
import json
import re
import uuid
from datetime import datetime
from datetime import timezone
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator, Optional, TextIO

from rey_lib.encryption import sha256_file
from rey_lib.logs import AppLogger, log_run_record, record_file_operation
from rey_lib.errors.error_utils import ConfigError

__all__ = [
    "blocked_display_reason",
    "bounded_text_preview",
    "capture_path_variables",
    "discover_inbox_files",
    "folder_children",
    "input_files",
    "input_tree_files",
    "is_hidden_path",
    "matched_tree_files",
    "matches_file_pattern",
    "move_to_failed",
    "move_to_processing",
    "move_to_stage",
    "move_to_success",
    "pattern_to_glob",
    "preview_file_for_display",
    "run_artifact_path",
    "delete_file",
    "export_db_root",
    "export_object_file_path",
    "export_build_manifest_path",
    "export_build_sql_path",
    "export_relative_posix",
    "cleanup_stale_files",
    "move_file",
    "copy_file",
    "file_operation_log_path",
    "find_named_files",
    "find_original_relative_path",
    "iter_file_operations",
    "log_file_operation",
    "open_text_file",
    "apply_file_movements",
    "read_text_file",
    "read_bytes_file",
    "visible_children",
    "visible_files",
]

_logger = AppLogger(__name__)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def input_files(
    folder: Path,
    pattern: str | Iterable[str],
    *,
    recursive: bool = False,
) -> list[Path]:
    """
    Return a sorted list of files matching one or more glob patterns in folder.

    Parameters
    ----------
    folder : Path
        Directory to scan.
    pattern : str | Iterable[str]
        Glob pattern or patterns (e.g. '*.csv' or ['*.ps1', '*.tr1']).
        Any ``{token}`` placeholders are converted to ``*`` before globbing,
        matching rey_loader transform-file behavior.
    recursive : bool
        When true, patterns are matched recursively under folder.

    Returns
    -------
    list[Path]
        Sorted list of matching file paths. Empty list if folder does
        not exist or no files match.
    """
    folder = Path(folder)
    if not folder.exists():
        _logger.debug("input_files: folder does not exist: %s", folder)
        return []

    matches: dict[str, Path] = {}
    for glob_pattern in _coerce_glob_patterns(pattern):
        iterator = folder.rglob(glob_pattern) if recursive else folder.glob(glob_pattern)
        for file_path in iterator:
            if file_path.is_file():
                matches[str(file_path)] = file_path
    return sorted(matches.values())


def visible_files(
    folder: Path,
    pattern: str | Iterable[str] = "*",
    *,
    recursive: bool = True,
) -> list[Path]:
    """Return non-hidden files in ``folder`` matching one or more glob patterns."""
    root = Path(folder)
    if not root.exists():
        _logger.debug("visible_files: folder does not exist: %s", root)
        return []

    return [
        path
        for path in input_files(root, pattern, recursive=recursive)
        if not is_hidden_path(path, root)
    ]


def input_tree_files(
    folder: Path,
    *,
    skip_suffixes: Iterable[str] = (".yaml", ".yml"),
) -> list[Path]:
    """Return non-hidden input files recursively under ``folder``."""
    root = Path(folder)
    if not root.exists():
        _logger.debug("input_tree_files: folder does not exist: %s", root)
        return []
    suffixes = {suffix.lower() for suffix in skip_suffixes}
    return sorted(
        path for path in root.rglob("*")
        if path.is_file()
        and not is_hidden_path(path, root)
        and path.suffix.lower() not in suffixes
    )


def matched_tree_files(
    folder: Path,
    pattern: str | Iterable[str],
    *,
    base_dir: Path | None = None,
    skip_suffixes: Iterable[str] = (".yaml", ".yml"),
) -> list[Path]:
    """Return recursive non-hidden files matching configured file patterns."""
    match_base = Path(base_dir) if base_dir is not None else Path(folder)
    return [
        file_path
        for file_path in input_tree_files(folder, skip_suffixes=skip_suffixes)
        if matches_file_pattern(file_path, pattern, match_base)
    ]


def find_named_files(folder: Path, filename: str) -> list[Path]:
    """Return recursive non-hidden files with the exact filename."""
    root = Path(folder)
    if not root.exists():
        _logger.debug("find_named_files: folder does not exist: %s", root)
        return []
    return [
        path
        for path in sorted(root.rglob(filename))
        if path.is_file() and not is_hidden_path(path, root)
    ]


def read_text_file(
    path: Path | str,
    *,
    encoding: str = "utf-8",
    errors: str = "strict",
) -> str:
    """Read a text file through the shared file utility boundary."""
    text = Path(path).read_text(encoding=encoding, errors=errors)
    record_file_operation("read", source_path=str(path))
    return text


def read_bytes_file(path: Path | str) -> bytes:
    """Read raw file bytes through the shared file utility boundary."""
    data = Path(path).read_bytes()
    record_file_operation("read", source_path=str(path))
    return data


def open_text_file(
    path: Path | str,
    mode: str = "r",
    *,
    encoding: str = "utf-8",
    errors: str | None = None,
) -> TextIO:
    """Open a text file through the shared file utility boundary."""
    file_path = Path(path).expanduser()
    if any(flag in mode for flag in ("a", "w", "x", "+")):
        file_path.parent.mkdir(parents=True, exist_ok=True)
    if errors is None:
        return file_path.open(mode, encoding=encoding)
    return file_path.open(mode, encoding=encoding, errors=errors)


def is_hidden_path(path: Path, root_path: Path) -> bool:
    """Return true when ``path`` has hidden relative path segments."""
    return any(part.startswith(".") for part in Path(path).relative_to(root_path).parts)


def capture_path_variables(
    path: Path | str,
    path_pattern: str,
) -> dict[str, str] | None:
    """Capture named variables from a path matched against a path pattern.

    ``path_pattern`` is a filesystem path in which each ``{name}`` segment
    stands for one variable. A braced name must occupy a whole path segment;
    every other segment is matched literally. Matching is segment-wise, so a
    captured value can never span a separator.

    Application-neutral and pure: it resolves nothing, reads no configuration,
    and touches no filesystem.

    Parameters
    ----------
    path : Path | str
        Concrete path to match.
    path_pattern : str
        Path pattern containing zero or more ``{name}`` segments.

    Returns
    -------
    dict[str, str] | None
        Captured name-to-value pairs, or ``None`` when the path does not match.

    Raises
    ------
    ValueError
        When a pattern segment mixes a braced name with other characters, uses
        an empty or malformed brace, or repeats a variable name.
    """
    pattern_parts = PurePosixPath(str(path_pattern)).parts
    names: list[str | None] = []
    for segment in pattern_parts:
        if "{" not in segment and "}" not in segment:
            names.append(None)
            continue
        if (
            segment.count("{") != 1
            or segment.count("}") != 1
            or not segment.startswith("{")
            or not segment.endswith("}")
        ):
            raise ConfigError(
                f"Path pattern segment must be a whole '{{name}}' or a literal: {segment}"
            )
        name = segment[1:-1]
        if not name:
            raise ConfigError(f"Path pattern segment has an empty name: {segment}")
        if name in names:
            raise ConfigError(f"Path pattern declares '{name}' more than once.")
        names.append(name)

    path_parts = PurePosixPath(str(path)).parts
    if len(path_parts) != len(pattern_parts):
        return None

    captured: dict[str, str] = {}
    for name, pattern_part, path_part in zip(names, pattern_parts, path_parts):
        if name is None:
            if pattern_part != path_part:
                return None
            continue
        if not path_part:
            return None
        captured[name] = path_part
    return captured


def visible_children(folder: Path, *, order_by: str = "name") -> list[Path]:
    """Return the immediate non-hidden entries of one directory, ordered.

    Directories sort before files, then by case-insensitive name by default.
    An explicit ``modified_desc`` order uses newest modification time first.
    Hidden entries are excluded by the shared ``is_hidden_path`` rule.

    Parameters
    ----------
    folder : Path
        Directory to list. One level only; no child is traversed.
    order_by : str
        ``name`` keeps the existing order. ``modified_desc`` keeps directories
        first, then newest modification time first, with names breaking ties.

    Returns
    -------
    list[Path]
        Immediate directory and file entries. Empty when ``folder`` does not
        exist or is not a directory.

    Raises
    ------
    OSError
        When an existing directory cannot be read. Callers own the presentation
        of that failure.
    """
    if order_by not in ("name", "modified_desc"):
        raise ValueError("Folder order must be name or modified_desc.")
    directory = Path(folder)
    if not directory.is_dir():
        _logger.debug("visible_children: not a directory: %s", directory)
        return []

    return sorted(
        (item for item in directory.iterdir() if not is_hidden_path(item, directory)),
        key=(lambda item: (item.is_file(), -item.stat().st_mtime_ns,
                           item.name.lower(), item.name)) if order_by == "modified_desc"
        else (lambda item: (item.is_file(), item.name.lower())),
    )


def folder_children(path: Path, root_path: Path | None = None) -> list[dict[str, Any]]:
    """Return a recursive non-hidden folder tree for display or inspection."""
    root = Path(root_path) if root_path is not None else Path(path)
    children: list[dict[str, Any]] = []

    children_iter = sorted(
        Path(path).iterdir(),
        key=lambda item: (item.is_file(), item.name.lower()),
    )
    for child in children_iter:
        if child.name.startswith("."):
            continue

        relative_path = child.relative_to(root).as_posix()
        if child.is_dir():
            children.append(
                {
                    "type": "directory",
                    "name": child.name,
                    "path": str(child),
                    "relative_path": relative_path,
                    "file_count": len(visible_files(child)),
                    "children": folder_children(child, root),
                }
            )
        elif child.is_file():
            children.append(
                {
                    "type": "file",
                    "name": child.name,
                    "path": str(child),
                    "relative_path": relative_path,
                }
            )

    return children


def bounded_text_preview(
    path: Path | str,
    max_bytes: int,
    *,
    encoding: str = "utf-8",
) -> dict[str, Any]:
    """Return a bounded text preview for one file."""
    file_path = Path(path)
    data = file_path.read_bytes()
    truncated = len(data) > max_bytes
    content = data[:max_bytes].decode(encoding, errors="replace")

    return {
        "name": file_path.name,
        "path": str(file_path),
        "size_bytes": len(data),
        "truncated": truncated,
        "content": content,
    }


def preview_file_for_display(
    raw_path: Path | str,
    *,
    approved_roots: Iterable[Path | str],
    max_bytes: int = 262_144,
    encoding: str = "utf-8",
) -> dict[str, Any]:
    """Validate and preview one selected file for console display.

    This helper returns safe metadata and bounded text content only when the file
    is under an approved Rey root and is not secret-like or binary. It performs no
    run-log interpretation.
    """
    from rey_lib.files.file import File

    path = _resolve_under_approved_roots(raw_path, approved_roots)
    shown = File(path)
    blocked = shown.display_refusal()
    stat = shown.stat()
    base = {
        "name": path.name,
        "path": str(path),
        "exists": True,
        "size_bytes": stat.st_size,
        "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
        "actions": ["view", "copy_path", "open_external", "download"],
    }
    if blocked:
        return {
            **base,
            "supported": False,
            "content": "",
            "truncated": False,
            "reason": blocked,
        }

    data = path.read_bytes()
    binary = shown.display_refusal(data)
    if binary:
        return {
            **base,
            "supported": False,
            "content": "",
            "truncated": False,
            "reason": binary,
        }

    truncated = len(data) > max_bytes
    content = data[:max_bytes].decode(encoding, errors="replace")
    return {
        **base,
        "supported": True,
        "content": content,
        "truncated": truncated,
        "reason": "",
    }


def pattern_to_glob(file_pattern: str) -> str:
    """
    Convert a configured file pattern with tokens to a filesystem glob.

    Examples
    --------
    ``tran_{yyyymmdd}.csv`` becomes ``tran_*.csv``.
    ``*.csv`` remains ``*.csv``.
    """
    return re.sub(r"\{[^}]+\}", "*", file_pattern)


def matches_file_pattern(
    file_path: Path,
    pattern: str | Iterable[str],
    base_dir: Path | None = None,
) -> bool:
    """Return true when ``file_path`` matches one configured file pattern."""
    names = [file_path.name]
    if base_dir is not None:
        try:
            names.append(file_path.relative_to(base_dir).as_posix())
        except ValueError:
            pass

    for glob_pattern in _coerce_glob_patterns(pattern):
        if any(fnmatch(name, glob_pattern) for name in names):
            return True
    return False


def discover_inbox_files(source_cfg: Any) -> list[Path]:
    """Return files in ``source_cfg.paths.inbox_path`` matching ``file_pattern``."""
    inbox = Path(source_cfg.paths.inbox_path).expanduser().resolve()
    inbox.mkdir(parents=True, exist_ok=True)
    pattern = getattr(source_cfg, "file_pattern", "*")
    return input_files(inbox, pattern)


def move_to_processing(
    file_path: Path,
    source_cfg: Any,
    *,
    state_ctx: Any = None,
    run_log: Any = None,
    app: str = "",
    pipeline: "str | None" = None,
) -> Path:
    """Move ``file_path`` to ``source_cfg.paths.processing_path``."""
    return move_to_stage(file_path, source_cfg, "processing", state_ctx=state_ctx, run_log=run_log, app=app, pipeline=pipeline)


def move_to_success(
    file_path: Path,
    source_cfg: Any,
    *,
    state_ctx: Any = None,
    run_log: Any = None,
    app: str = "",
    pipeline: "str | None" = None,
) -> Path:
    """Move ``file_path`` to ``source_cfg.paths.success_path``."""
    return move_to_stage(file_path, source_cfg, "success", state_ctx=state_ctx, run_log=run_log, app=app, pipeline=pipeline)


def move_to_failed(
    file_path: Path,
    source_cfg: Any,
    *,
    state_ctx: Any = None,
    run_log: Any = None,
    app: str = "",
    pipeline: "str | None" = None,
) -> Path:
    """Move ``file_path`` to ``source_cfg.paths.failed_path``."""
    return move_to_stage(file_path, source_cfg, "failed", state_ctx=state_ctx, run_log=run_log, app=app, pipeline=pipeline)


def move_to_stage(
    file_path: Path,
    source_cfg: Any,
    stage: str,
    *,
    state_ctx: Any = None,
    run_log: Any = None,
    app: str = "",
    pipeline: "str | None" = None,
) -> Path:
    """Move ``file_path`` to a configured stage path on ``source_cfg.paths``."""
    dest_dir = Path(getattr(source_cfg.paths, f"{stage}_path")).expanduser().resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    return move_file(file_path, dest_dir, state_ctx=state_ctx, run_log=run_log, app=app, pipeline=pipeline, reason=stage)


def _coerce_glob_patterns(pattern: str | Iterable[str]) -> list[str]:
    """Normalize one or more configured file patterns to glob strings."""
    if isinstance(pattern, str):
        raw_patterns = [pattern]
    else:
        raw_patterns = [str(item) for item in pattern]

    glob_patterns = {
        pattern_to_glob(item.strip())
        for item in raw_patterns
        if item and item.strip()
    }
    return sorted(glob_patterns or {"*"})


def _resolve_under_approved_roots(
    raw_path: Path | str,
    approved_roots: Iterable[Path | str],
) -> Path:
    """Resolve a file and require it to live under one approved root."""
    path = Path(raw_path).expanduser().resolve()
    roots = [Path(root).expanduser().resolve() for root in approved_roots if root]
    if not roots:
        raise ConfigError("No approved roots configured for file preview.")
    for root in roots:
        try:
            path.relative_to(root)
            break
        except ValueError:
            continue
    else:
        from rey_lib.files.file_routing import FileRoutingError  # noqa: PLC0415 -- import cycle
        raise FileRoutingError(f"Path is outside approved roots: {path}")

    if not path.exists():
        raise FileNotFoundError(f"Path does not exist: {path}")
    if not path.is_file():
        from rey_lib.files.file_routing import FileRoutingError  # noqa: PLC0415 -- import cycle
        raise FileRoutingError(f"Path is not a file: {path}")
    return path


def blocked_display_reason(path: Path | str, data: bytes | None = None) -> str:
    """Compatibility delegate for Console imports (backlog 1131): ``File.display_refusal``.

    Whether a file may be shown as text is the File's own rule (#1133); this
    owns none of it.
    """
    from rey_lib.files.file import File

    return File(Path(path)).display_refusal(data)


def run_artifact_path(
    base_dir: Path | str,
    artifact_name: str,
    run_timestamp: str,
    extension: str,
) -> Path:
    """
    Construct the path for a run-created artifact (SGC_Rey_Run_ID_Standard).

    This is the single, centralized place run-artifact filenames are built. Every
    run-created artifact embeds the run timestamp immediately before the extension,
    following the universal pattern ``<artifact_name>.<run_timestamp>.<extension>``
    (e.g. ``postgres_version_lint_comment.20260706_091845.jsonl``). The append-only run log is not an
    exception to this rule.

    Collision handling: a previous run is never silently overwritten. If a file with
    the same run_timestamp already exists, a short filename-safe suffix is inserted
    after the run_timestamp segment.

    Parameters
    ----------
    base_dir : Path | str
        Directory the artifact is written to (created by the caller).
    artifact_name : str
        Base artifact name, e.g. ``"postgres_version_lint_comment"`` or ``"llm_package"``.
    run_timestamp : str
        Filename-safe run timestamp (``YYYYMMDD_HHMMSS``) from runtime context.
    extension : str
        File extension, with or without a leading dot (e.g. ``"jsonl"``, ``".md"``).

    Returns
    -------
    Path
        Absolute artifact path, with a short suffix appended to the run_timestamp
        segment only when a same-timestamp file already exists.
    """
    directory = Path(base_dir)
    ext = extension.lstrip(".")
    candidate = directory / f"{artifact_name}.{run_timestamp}.{ext}"
    if not candidate.exists():
        return candidate.resolve()

    # Collision: append a short, filename-safe suffix rather than overwrite.
    suffix = uuid.uuid4().hex[:4]
    collided = directory / f"{artifact_name}.{run_timestamp}_{suffix}.{ext}"
    return collided.resolve()


def file_type_for_suffix(suffix: str) -> str:
    """Compatibility delegate for Console imports (backlog 1131): ``File.type_for_suffix``.

    Which format a suffix names is File's answer (#1133); this owns none of it.
    """
    from rey_lib.files.file import File

    return File.type_for_suffix(suffix)


def _path_within(path: Path, root: Path) -> bool:
    """Return whether ``path`` is ``root`` or lives beneath it."""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def file_reference_metadata(
    raw_path: Path | str,
    *,
    approved_roots: Iterable[Path | str],
) -> dict[str, Any]:
    """Return safe on-disk metadata for one referenced file, without reading content.

    Validates the path under approved Rey roots and returns name/path/exists/size/
    modified/actions — the file-side metadata for a run-log file reference
    (SGC_Rey_Run_Backend_Helper_API). Unlike ``preview_file_for_display``, a
    still-approved path that no longer exists is reported as ``exists=False`` rather
    than raising. Content preview belongs to that helper; run-log interpretation
    belongs to log_utils.
    """
    path = Path(raw_path).expanduser().resolve()
    roots = [Path(root).expanduser().resolve() for root in approved_roots if root]
    if not roots:
        raise ConfigError("No approved roots configured for file metadata.")
    if not any(_path_within(path, root) for root in roots):
        from rey_lib.files.file_routing import FileRoutingError  # noqa: PLC0415 -- import cycle
        raise FileRoutingError(f"Path is outside approved roots: {path}")
    from rey_lib.files.file import FileSystemEntry  # noqa: PLC0415 -- import cycle
    entry = FileSystemEntry(path)
    if not entry.exists():
        return {
            "name": path.name,
            "path": str(path),
            "exists": False,
            "size_bytes": 0,
            "modified_at": "",
            "actions": ["copy_path"],
        }
    stat = entry.stat()
    return {
        "name": path.name,
        "path": str(path),
        "exists": True,
        "size_bytes": stat.st_size,
        "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
        "actions": ["view", "copy_path", "open_external", "download"],
    }


def delete_file(path: Path | str) -> bool:
    """Delete one file if it exists and return whether anything was removed."""
    file_path = Path(path).expanduser()
    from rey_lib.files.file import FileSystemEntry  # noqa: PLC0415 -- import cycle
    entry = FileSystemEntry(file_path)
    if not entry.exists():
        return False
    if not entry.is_file():
        from rey_lib.files.file_routing import FileRoutingError  # noqa: PLC0415 -- import cycle
        raise FileRoutingError(f"Path is not a file: {file_path}")
    entry.delete()
    record_file_operation("delete", source_path=str(file_path))
    return True


def export_db_root(output_root: Path | str, provider: str, database: str) -> Path:
    """Return export root folder for one provider/database pair."""
    return Path(output_root).expanduser() / provider / database


def export_object_file_path(
    db_root: Path | str,
    schema: str,
    object_type: str,
    file_name: str,
) -> Path:
    """Return full object SQL file path under export root."""
    return Path(db_root) / schema / object_type / file_name


def export_build_manifest_path(db_root: Path | str) -> Path:
    """Return build manifest path under export root."""
    return Path(db_root) / "build" / "build_manifest.json"


def export_build_sql_path(db_root: Path | str) -> Path:
    """Return build SQL path under export root."""
    return Path(db_root) / "build" / "build_database.sql"


def export_relative_posix(path: Path | str, root: Path | str) -> str:
    """Return path relative to root in forward-slash format."""
    return Path(path).relative_to(Path(root)).as_posix()


def cleanup_stale_files(
    root: Path | str,
    keep_files: set[Path | str],
) -> list[str]:
    """Delete files under root that are not in keep_files and return removed relpaths."""
    root_path = Path(root)
    keep_resolved = {Path(path).resolve() for path in keep_files}
    removed: list[str] = []

    for existing in visible_files(root_path, "*", recursive=True):
        if not existing.is_file():
            continue
        if existing.resolve() in keep_resolved:
            continue
        if delete_file(existing):
            removed.append(existing.relative_to(root_path).as_posix())

    return removed

def move_file(
    src: Path,
    dest_dir: Path,
    dest_name: Optional[str] = None,
    *,
    state_ctx: Any = None,
    run_log: Any = None,
    app: str = "",
    pipeline: str | None = None,
    reason: str = "",
    original_source: Path | str | None = None,
    metadata: dict[str, Any] | None = None,
) -> Path:
    """
    Move a file to a destination directory.

    Creates the destination directory if it does not exist. If a file
    with the same name already exists in dest_dir it is overwritten.

    Parameters
    ----------
    src : Path
        Full path of the file to move.
    dest_dir : Path
        Destination directory. Created if it does not exist.
    dest_name : Optional[str]
        Destination filename. If None, keeps src.name.
    run_log : Any
        The run log the file-operation record is written through. When absent
        the operation is recorded against the ambient bound run instead.
    state_ctx : Any
        Optional context with ``config_root``. When provided, a file-operation
        record is appended after the move succeeds.

    Returns
    -------
    Path
        Full path of the file in its new location.

    Raises
    ------
    FileNotFoundError
        If src does not exist.
    OSError
        If the move fails for any reason.
    """
    src      = Path(src)
    dest_dir = Path(dest_dir)
    from rey_lib.files.file import FileSystemEntry  # noqa: PLC0415 -- import cycle
    entry = FileSystemEntry(src)

    if not entry.exists():
        raise FileNotFoundError(f"Source file not found: {src}")

    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / (dest_name if dest_name else src.name)
    entry.move_to(dest)
    _logger.debug("Moved: %s → %s", src, dest)
    if run_log is not None:
        try:
            log_file_operation(
                state_ctx,
                run_log,
                app=app,
                pipeline=pipeline,
                source=src,
                destination=dest,
                reason=reason,
                original_source=original_source,
                metadata=metadata,
            )
        except Exception as exc:  # noqa: BLE001
            _logger.warning("Could not write file movement record for '%s': %s", src.name, exc)
    else:
        record_file_operation("move", source_path=str(src), target_path=str(dest))
    return dest


def copy_file(
    src: Path,
    dest_dir: Path,
    dest_name: Optional[str] = None,
    *,
    state_ctx: Any = None,
    run_log: Any = None,
    app: str = "",
    pipeline: str | None = None,
    reason: str = "",
    original_source: Path | str | None = None,
    metadata: dict[str, Any] | None = None,
) -> Path:
    """
    Copy a file byte-for-byte to a destination directory.

    Creates the destination directory if it does not exist and overwrites any
    existing file of the same name. The copy is byte-identical to the source —
    content, delimiter, quoting, encoding, blank lines, line endings, and
    whitespace are all preserved; no parsing or re-serialisation occurs.

    Parameters mirror :func:`move_file`. When ``run_log`` is provided a
    file-operation record is appended after the copy succeeds.

    Parameters
    ----------
    src : Path
        Full path of the file to copy.
    dest_dir : Path
        Destination directory. Created if it does not exist.
    dest_name : Optional[str]
        Destination filename. If None, keeps src.name.
    run_log : Any
        The run log the file-operation record is written through. When absent
        the operation is recorded against the ambient bound run instead.
    state_ctx : Any
        Optional context for the file-operation record.

    Returns
    -------
    Path
        Full path of the copied file.

    Raises
    ------
    FileNotFoundError
        If src does not exist.
    OSError
        If the copy fails for any reason.
    """
    src      = Path(src)
    dest_dir = Path(dest_dir)
    from rey_lib.files.file import FileSystemEntry  # noqa: PLC0415 -- import cycle
    entry = FileSystemEntry(src)

    if not entry.exists():
        raise FileNotFoundError(f"Source file not found: {src}")

    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / (dest_name if dest_name else src.name)
    entry.copy_to(dest)
    _logger.debug("Copied: %s → %s", src, dest)
    if run_log is not None:
        try:
            log_file_operation(
                state_ctx,
                run_log,
                app=app,
                pipeline=pipeline,
                source=src,
                destination=dest,
                reason=reason,
                original_source=original_source,
                metadata=metadata,
            )
        except Exception as exc:  # noqa: BLE001
            _logger.warning("Could not write file copy record for '%s': %s", src.name, exc)
    else:
        record_file_operation("copy", source_path=str(src), target_path=str(dest))
    return dest


def file_operation_log_path(ctx: Any) -> Path:
    """Return the configured file-operation JSONL path for ``ctx``."""
    paths = getattr(ctx, "paths", None)
    if hasattr(paths, "resolve"):
        return paths.resolve("file_operations_state")
    raise ConfigError(
        "ctx.paths is required — build ctx with build_ctx_from_path."
    )


def log_file_operation(
    ctx: Any,
    run_log: Any,
    *,
    source: Path | str,
    destination: Path | str,
    app: str = "",
    pipeline: str | None = None,
    action: str = "move",
    reason: str = "",
    original_source: Path | str | None = None,
    run_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append one successful file operation event to the configured JSONL state."""
    src = Path(source).expanduser()
    dest = Path(destination).expanduser()
    original = Path(original_source).expanduser() if original_source else src
    environment_root = _display_root(ctx)

    record: dict[str, Any] = {
        "operation_id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "app": app,
        "pipeline": pipeline or getattr(ctx, "pipeline_name", None),
        "operation": action,
        "action": action,
        "reason": reason,
        "source": _display_path(src, environment_root),
        "destination": _display_path(dest, environment_root),
        "original_source": _display_path(original, environment_root),
        "source_abs": str(src.resolve()),
        "destination_abs": str(dest.resolve()),
        "original_source_abs": str(original.resolve()),
        "file_fingerprint": _file_operation_fingerprint(dest if dest.exists() else src),
    }
    if run_id:
        record["run_id"] = run_id
    if metadata:
        record["metadata"] = metadata

    log_run_record(run_log, "FILE_OPERATION", **record)
    return record


def iter_file_operations(ctx: Any) -> Iterator[dict[str, Any]]:
    """Yield file-operation state records, skipping blank or malformed lines."""
    path = file_operation_log_path(ctx)
    if not path.exists():
        return

    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                if "operation" not in record and "action" in record:
                    record["operation"] = record["action"]
                yield record


def _file_operation_fingerprint(path: Path) -> dict[str, Any]:
    """Return a stable fingerprint for a file-operation target when available."""
    file_path = Path(path).expanduser()
    fingerprint: dict[str, Any] = {
        "name": file_path.name,
        "exists": file_path.exists(),
    }
    if not file_path.is_file():
        return fingerprint

    stat = file_path.stat()
    fingerprint.update(
        {
            "size_bytes": stat.st_size,
            "sha256": sha256_file(file_path),
        }
    )
    return fingerprint


def find_original_relative_path(ctx: Any, *, pipeline: str, file_name: str) -> Path | None:
    """Find the latest original inbox-relative path for ``file_name``."""
    suffix = f"data/pipelines/{pipeline}/inbox/"
    found: Path | None = None

    for record in iter_file_operations(ctx):
        if record.get("pipeline") not in {pipeline, None, ""}:
            continue
        for key in ("original_source", "original_source_abs", "source", "source_abs"):
            raw = str(record.get(key, ""))
            if not raw.endswith(file_name):
                continue
            normalized = raw.replace("\\", "/")
            if suffix not in normalized:
                continue
            relative = normalized.split(suffix, 1)[1]
            if relative and "/" in relative:
                found = Path(relative)

    return found


def apply_file_movements(paths: Any, file_movements: Any) -> int:
    """Apply file movement rules for one data source.

    This pipeline is independent from transform/load and is intended for
    pre-transform intake (e.g. downloads folder -> inbox folder).

    Supported name transforms:
        - date_range_from_column

    Parameters
    ----------
    paths : Any
        Data-source paths namespace.
    file_movements : Any
        file_movements namespace containing filename_pattern, name_transforms,
        and success movement instructions.

    Returns
    -------
    int
        Number of files moved.

    Raises
    ------
    ValueError
        If required movement config is missing or invalid.
    """
    if file_movements is None:
        return 0

    pattern: str = getattr(file_movements, "filename_pattern", "*")
    success: Any = getattr(file_movements, "success", None)
    if not success:
        return 0

    first_move = getattr(success[0], "move", None)
    if first_move is None:
        raise ConfigError("file_movements.success[0].move is required.")

    source_key = getattr(first_move, "from", None)
    dest_key = getattr(first_move, "to", None)
    if source_key is None or dest_key is None:
        raise ConfigError("file_movements.success[0].move requires 'from' and 'to'.")

    source_dir = _resolve_path_key(paths, source_key)
    dest_dir = _resolve_path_key(paths, dest_key)
    files = input_files(source_dir, pattern)

    if not files:
        return 0

    name_transforms: list[Any] = list(getattr(file_movements, "name_transforms", []) or [])

    moved = 0
    for file_path in files:
        dest_name = _resolve_dest_name(file_path, name_transforms)
        move_file(file_path, dest_dir, dest_name=dest_name)
        moved += 1

    return moved


def _resolve_path_key(paths: Any, key: str) -> Path:
    """Resolve a named path key from a data-source paths namespace."""
    value = getattr(paths, key, None)
    if value is None:
        raise ConfigError(f"Path key '{key}' not found in data source paths.")
    return Path(value)


def _resolve_dest_name(file_path: Path, name_transforms: list[Any]) -> str:
    """Resolve final destination filename after applying name transforms."""
    if not name_transforms:
        return file_path.name

    transform = name_transforms[0]
    transform_type: str = getattr(transform, "type", "")

    if transform_type == "date_range_from_column":
        return _apply_date_range_from_column(file_path, transform)

    raise ConfigError(f"Unsupported name_transform type: '{transform_type}'.")


def _apply_date_range_from_column(file_path: Path, transform: Any) -> str:
    """Create destination filename using min/max date values from one CSV column."""
    source_column: str = getattr(transform, "source_column")
    date_format: str = getattr(transform, "date_format")
    output_template: str = getattr(transform, "output_template")
    output_format: str = getattr(transform, "output_format")

    start_date, end_date = _read_date_range_from_column(
        file_path=file_path,
        source_column=source_column,
        date_format=date_format,
    )
    return output_template.format(
        start_date=start_date.strftime(output_format),
        end_date=end_date.strftime(output_format),
    )


def _read_date_range_from_column(
    file_path: Path,
    source_column: str,
    date_format: str,
) -> tuple[datetime, datetime]:
    """Read CSV rows and return (min_date, max_date) from source_column.

    The movement-naming decision is this rule's; reading the records is the CSV
    file's own (#1133). Naming the column as the required header locates the
    header line wherever it sits in the opening window, and the delimiter is
    detected, as this rule has always read.
    """
    # Imported here because the data file package reaches this module; a
    # module-level import would close the cycle.
    from rey_lib.files.data_file import DataFile  # noqa: PLC0415 -- import cycle

    dates: list[datetime] = []

    rows = DataFile.for_path(
        file_path, file_type="CSV", encoding="utf-8-sig",
        delimiter=None, required_header=[source_column],
    ).read()
    if not any(source_column in row for row in rows):
        from rey_lib.data.errors import DataStructureError  # noqa: PLC0415 -- import cycle
        raise DataStructureError(f"Column '{source_column}' not found in file.")
    for row in rows:
        raw = (row.get(source_column, "") or "").strip()
        if not raw:
            continue
        try:
            dates.append(datetime.strptime(raw, date_format))
        except ValueError:
            _logger.debug(
                "Skipping an unparseable %s value in %s",
                source_column,
                file_path.name,
            )

    if not dates:
        from rey_lib.data.errors import DataStructureError  # noqa: PLC0415 -- import cycle
        raise DataStructureError(
            f"No parseable values found for column '{source_column}' in '{file_path.name}'."
        )

    return min(dates), max(dates)


def _display_root(ctx: Any) -> Path | None:
    """Return the installation root path used to make file paths relative in records."""
    paths = getattr(ctx, "paths", None)
    if hasattr(paths, "resolve"):
        try:
            return paths.resolve("root")
        except Exception:
            pass
    return None


def _display_path(path: Path, environment_root: Path | None) -> str:
    resolved = path.resolve()
    if environment_root is not None:
        try:
            return resolved.relative_to(environment_root).as_posix()
        except ValueError:
            pass
    return str(resolved)
