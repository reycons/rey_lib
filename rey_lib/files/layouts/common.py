"""
Shared orchestration helpers for file_operator layout handlers.

These helpers are layout-agnostic: effective-setting resolution, the redaction
plan, the output writer, and the per-file summary. Raw file reading is provided
by ``rey_lib.files``; each layout handler parses the raw content itself.

Public API
----------
effective_max_sample_rows Resolve the governed row limit from args.
effective_encoding    Resolve encoding from args, else the code default.
effective_delimiter   Resolve delimiter from args, else the code default.
prepare_redaction     Build the (redact_columns, mask_types) plan.
write_outputs         Write the redacted sample and the profile JSON.
log_summary           Log a per-file completion summary.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rey_lib.files import primitive_file_io
from rey_lib.logs import AppLogger, log_artifact_reference, log_row_count, record_file_write
from rey_lib.redaction.registry import RedactionRegistry


__all__: list[str] = [
    "write_outputs",
    "log_summary",
    "log_summary_counts",
]

_log = AppLogger("data_engine.layouts")


def write_outputs(
    ctx:          Any, run_log,
    file_path:    Path,
    output_dir:   Path,
    sample_lines: list[str],
    profile:      dict[str, Any],
) -> None:
    """Write the two output artifacts for one processed file.

    Parameters
    ----------
    ctx : Any
        Application context — passed to write_file for state logging.
    file_path : Path
        Original source file — used to derive output file names.
    output_dir : Path
        Destination directory.  Created if absent.
    sample_lines : list[str]
        Raw redacted lines to write to the sample file.
    profile : dict[str, Any]
        Structured profile from ``profile_rows``.
    """
    stem = file_path.stem
    ext  = file_path.suffix.lower()
    _state = {
        "state_ctx": ctx,
        "app": "data_engine",
        "pipeline": getattr(ctx, "pipeline_name", None),
        "reason": "profiled",
    }

    source_path = str(file_path)

    sample_path = output_dir / f"{stem}.redacted.sample{ext}"
    primitive_file_io.write_text(sample_path, "\n".join(sample_lines))
    record_file_write(sample_path, **_state)
    _log.info("wrote sample:  %s", sample_path)
    # The redacted sample is a first-class, safe-to-preview redactor artifact; the
    # console prefers it over the original source file
    # (SGC_Rey_Console_Run_Artifact_Evidence_And_File_Inspector).
    log_artifact_reference(run_log, str(sample_path), role="redacted_sample", producer="redactor",
        artifact_group="profiles", producing_app="data_engine",
        artifact_type="redacted_file", source_path=source_path,
        viewer_type="file", safe_to_preview=True,
    )

    profile_path = output_dir / f"{stem}.profile.json"
    primitive_file_io.write_text(
        profile_path, json.dumps(profile, default=str, indent=2, sort_keys=False))
    record_file_write(profile_path, **_state)
    _log.info("wrote profile: %s", profile_path)
    log_artifact_reference(run_log, str(profile_path), role="profile", producer="redactor",
        artifact_group="profiles", producing_app="data_engine",
        artifact_type="profile", source_path=source_path,
        viewer_type="file", safe_to_preview=True,
    )


def log_summary(
    ctx:      Any, run_log,
    name:     str,
    registry: RedactionRegistry,
    total:    int,
    sampled:  int,
) -> None:
    """Log a per-file completion summary with redaction counts."""
    log_summary_counts(ctx, run_log, name, registry.summary(), total, sampled)


def log_summary_counts(
    ctx:               Any, run_log,
    name:              str,
    redaction_summary: dict[str, int],
    total:             int,
    sampled:           int,
) -> None:
    """Emit one file-level summary and shared row-count evidence."""
    active_counts = {col: n for col, n in redaction_summary.items() if n > 0}
    _log.info(
        "%s: complete — total=%d  sampled=%d  redacted_values=%s",
        name, total, sampled, active_counts,
    )
    log_row_count(run_log,
        count_name="rows_total",
        count=total,
        subject=name,
    )
    log_row_count(run_log,
        count_name="rows_sampled",
        count=sampled,
        subject=name,
    )
    log_row_count(run_log,
        count_name="redacted_values",
        count=sum(active_counts.values()),
        subject=name,
        redacted_columns=sorted(active_counts),
    )
