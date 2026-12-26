"""
Delimited-file layout handler.

Redacts the configured fields between delimiters on each line, preserving the
raw line so only the sensitive values are substituted (original quoting and
spacing are kept). It does not judge whether a row is "valid" by column count —
it only needs to know where the header is to map redaction columns to delimiter
positions. Raw reading is delegated to ``rey_lib.files``.

Two optional redact.yaml hints affect header handling:

  - ``header_contains``  : locate the header row by a token it contains,
                           skipping any title/blank lines before it.
  - ``skip_blank_lines`` : ignore blank lines after the detected header.

When ``header_contains`` is absent, the handler deterministically detects the
header from the in-memory source rows used by the existing profiling pass.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from rey_lib.logs import AppLogger

from rey_lib.files.error_utils import InputError
from rey_lib.files.file_types import update_file_type_artifact
from rey_lib.files.inspection import write_inspection_artifact
from rey_lib.files.layouts import layout
from rey_lib.files.layouts.common import log_summary_counts, write_outputs
from rey_lib.files.profile_layouts.delimited import (
    build_csv_parts,
    build_single_file_profile,
)

_log = AppLogger(__name__)


@layout("delimited")
def process(ctx: Any, run_log, file_path: Path, output_dir: Path, args: Any) -> None:
    """Delimited pipeline: read raw → locate header → redact → sample → write.

    Parameters
    ----------
    ctx : Any
        Application context (used for output state logging).
    file_path : Path
        Source delimited file.
    output_dir : Path
        Destination directory for output artifacts.
    args : Any
        Parsed CLI/feed arguments (delimiter, encoding, redaction, hints).
    """
    parts = build_csv_parts(file_path, args, error=InputError)
    prof = build_single_file_profile(parts, args, error=InputError)

    warnings = prof.get("llm_hints", {}).get("warnings") or []
    if warnings:
        _log.warning("%s: profile warnings — %s", file_path.name, warnings)

    write_outputs(ctx, run_log, file_path, output_dir, [parts.header_line] + parts.sampled_lines, prof
    )
    inspection_path = write_inspection_artifact(ctx, run_log,
        output_dir,
        source_file=file_path.name,
        source_text_sha256=parts.source_text_sha256,
        delimiter=parts.delimiter,
        encoding=parts.encoding,
        rows=parts.inspection_rows,
    )
    update_file_type_artifact(ctx, run_log,
        output_dir,
        header_fields=parts.header_fields,
        header_index=parts.header_index,
        header_line=parts.header_line,
        source_files=[file_path.name],
        profile=prof,
        profile_artifacts=[f"{file_path.stem}.profile.json"],
        inspection_artifacts=[inspection_path.name],
        filename_regex=getattr(args, "classification_filename_regex", None),
    )

    log_summary_counts(ctx, run_log,
        file_path.name,
        parts.redaction_summary,
        parts.data_line_count,
        len(parts.sampled_lines),
    )
