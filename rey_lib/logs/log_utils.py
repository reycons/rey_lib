"""Public compatibility facade for the shared logging subsystem.

Implementation lives in focused modules under :mod:`rey_lib.logs`. This module
remains the stable public import surface for existing applications and tests.
"""

from __future__ import annotations

from rey_lib.logs.artifact_records import (
    log_artifact_reference,
)
from rey_lib.logs.execution_records import (
    log_app_execution,
    log_execution_plan,
    log_run_complete,
    log_run_start,
    log_run_summary,
    log_row_count,
    log_step_end,
    monotonic_ms,
    log_step_failure,
    log_step_start,
    log_validation_result,
)
from rey_lib.logs.file_records import (
    log_config_file_manifest,
    log_config_file_reference,
    log_file_operation,
    log_input_discovered,
    log_input_file_reference,
    record_file_operation,
    record_file_write,
)
from rey_lib.logs.record_enrichment import (
    EXECUTION_RECORD_TYPES,
    FILES_RECORD_SUBGROUP,
    RUN_RESULT_RECORD_TYPES,
    bind_correlation,
    bind_run,
    bound_run_log,
    bind_step,
    clear_correlation,
    clear_run,
    clear_step,
    current_correlation,
    current_run,
    current_step,
    log_run_record,
    require_run_id,
    sanitize_command_arguments,
    sanitize_log_value,
)
from rey_lib.logs.record_validation import validate_run_log_completeness
from rey_lib.logs.run_log import TYPE_PAYLOAD_COLUMNS, RunLogRecord, payload_column
from rey_lib.logs.sql_records import log_sql_execution

__all__ = [
    "require_run_id",
    "sanitize_log_value",
    "sanitize_command_arguments",
    "log_run_record",
    "log_run_start",
    "log_execution_plan",
    "log_step_start",
    "log_step_end",
    "monotonic_ms",
    "log_step_failure",
    "log_run_complete",
    "log_run_summary",
    "log_app_execution",
    "log_input_discovered",
    "log_input_file_reference",
    "log_config_file_reference",
    "log_config_file_manifest",
    "log_file_operation",
    "record_file_operation",
    "record_file_write",
    "log_sql_execution",
    "log_row_count",
    "log_validation_result",
    "log_artifact_reference",
    "validate_run_log_completeness",
    "bind_run",
    "bound_run_log",
    "clear_run",
    "current_run",
    "bind_step",
    "clear_step",
    "current_step",
    "bind_correlation",
    "clear_correlation",
    "current_correlation",
    "EXECUTION_RECORD_TYPES",
    "RUN_RESULT_RECORD_TYPES",
    "TYPE_PAYLOAD_COLUMNS",
    "RunLogRecord",
    "payload_column",
    "FILES_RECORD_SUBGROUP",
]
