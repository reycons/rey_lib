"""Execution lifecycle record helpers for shared run logs."""

from __future__ import annotations

import time

import uuid
from typing import Any

from rey_lib.logs.record_enrichment import log_run_record


def log_run_start(run_log: 'RunLog', **fields: Any) -> None:
    """Append a RUN_START execution record marking the start of the run.

    The first lifecycle operation of the run's record in the control database.
    """
    # The batch already exists. It is started where the run-starting Control is
    # created, which is before anything can ask for a parent step -- so this
    # writer records that the run started and does not establish what it runs
    # under.
    run_log.append("RUN_START", **fields)


def log_execution_plan(run_log: 'RunLog', *, total_steps: int,
                       steps: list[dict[str, Any]], **fields: Any) -> None:
    """Append one EXECUTION_PLAN execution record describing the ordered plan.

    Emitted once per run, after RUN_START and before the first STEP_START, so the
    run log is the durable source of truth for step count, order, and identity
    (SGC_Pipeline_Coordinator_Execution_Plan_Record). ``run_id``, ``run_timestamp``,
    and ``pipeline_name`` are enriched by the shared logging layer.
    """
    run_log.append("EXECUTION_PLAN",
        total_steps=total_steps, steps=list(steps), **fields,
    )


def log_step_start(run_log: 'RunLog', step_name: str, step_sequence: int,
                   step_type: str = "", step_id: str = "", *, run: Any = None,
                   **fields: Any) -> tuple[int | None, int | None]:
    """Append a STEP_START record for one step and open its batch step.

    ``run`` is the step's own Run (#1989): the record is written at its position.
    Returns the STEP_START record's id and the batch step id opened; both are the
    Run's, which places its later records beneath the one and closes the other
    through ``log_step_end``.
    """
    started = run_log.append("STEP_START", run=run,
        step_name=step_name, step_sequence=step_sequence, step_type=step_type,
        step_id=step_id or fields.pop("step_id", ""),
        **fields,
    )
    return started, run_log.open_step(step_name, step_sequence, step_type)


def monotonic_ms(started: float) -> int:
    """Return whole milliseconds elapsed since a ``time.monotonic()`` mark.

    Here because this module defines ``duration_ms``, so the unit that field is
    written in is decided once, beside the field, rather than separately by
    each caller that fills it.

    Monotonic, never wall clock. ``rey_lib.logs.run_summary`` derives a duration
    between two ISO timestamps, which is the right answer for a record that
    only carries timestamps -- but a duration measured while the work runs must
    not move when the clock is adjusted.

    Args:
        started: What ``time.monotonic()`` returned when the work began.

    Returns:
        Elapsed milliseconds, never negative.
    """
    return int((time.monotonic() - started) * 1000)


def log_step_end(run_log: 'RunLog', step_name: str, status: str, *,
                 batch_step_id: int | None, run: Any = None, message: str = "",
                 **fields: Any) -> None:
    """Append a STEP_END execution record with the step status (success/failure/skipped).

    ``batch_step_id`` is what ``log_step_start`` returned to the caller's Run: the
    step closed is the one that Run opened (#1989). ``run`` is that Run.
    """
    run_log.append("STEP_END", run=run,
        step_name=step_name, status=status, message=message, **fields,
    )
    run_log.close_step(status, message, batch_step_id=batch_step_id)


def log_run_complete(run_log: 'RunLog', status: str, *, message: str = "", **fields: Any) -> None:
    """Append a RUN_COMPLETE execution record with the final run status."""
    # The completion record lands before the batch it belongs to is ended, and
    # ending it is the Control lifecycle's: Control closes its own batch when
    # it is collected, and closes the steps beneath it first -- neither of
    # which this writer has any way to do.
    run_log.append("RUN_COMPLETE", status=status, message=message, **fields)


def log_run_summary(run_log: 'RunLog', summary: dict[str, Any]) -> None:
    """Append a deterministic RUN_SUMMARY run-result record (no LLM required)."""
    run_log.append("RUN_SUMMARY", summary=summary)


def log_step_failure(
    run_log: 'RunLog',
    *,
    failed_step_id: str,
    failed_step_name: str,
    message: str,
    error_type: str = "",
    error_message: str = "",
    sanitized_exception: str = "",
    sanitized_traceback: str = "",
    exit_code: int | None = None,
    related_path: str = "",
    related_artifact_id: str = "",
    traceback_summary: str = "",
    run: Any = None,
    **fields: Any,
) -> str:
    """Append STEP_FAILURE evidence and return its failure record id.

    ``run`` is the failed step's own Run (#1989); the record is written at its
    position.
    """
    failure_record_id = str(fields.pop("failure_record_id", "") or uuid.uuid4())
    payload: dict[str, Any] = {
        "failure_record_id": failure_record_id,
        "status": "failed",
        "failed_step_id": failed_step_id,
        "failed_step_name": failed_step_name,
        "message": message,
        "error_type": error_type,
        "error_message": error_message,
        "sanitized_exception": sanitized_exception,
        "sanitized_traceback": sanitized_traceback,
        "related_path": related_path,
        "related_artifact_id": related_artifact_id,
        "traceback_summary": traceback_summary,
        **fields,
    }
    if exit_code is not None:
        payload["exit_code"] = exit_code
    # The whole failure, in the column that is about failures. Spreading it
    # put half a failure in `fields` and a sentence in `error_message`, so
    # querying one meant reading two shapes.
    run_log.append("STEP_FAILURE", run=run, message=message, error_message=payload)
    return failure_record_id


def log_app_execution(
    run_log: 'RunLog',
    *,
    app: str,
    entrypoint: str = "",
    arguments_redacted: list[Any] | None = None,
    working_directory: str = "",
    status: str,
    exit_code: int | None = None,
    duration_ms: int | None = None,
    stdout_summary: str = "",
    stderr_summary: str = "",
    **fields: Any,
) -> None:
    """Append APP_EXECUTION evidence for one app or external process invocation."""
    payload: dict[str, Any] = {
        "app": app,
        "entrypoint": entrypoint,
        "arguments_redacted": list(arguments_redacted or []),
        "working_directory": working_directory,
        "status": status,
        "stdout_summary": stdout_summary,
        "stderr_summary": stderr_summary,
        **fields,
    }
    if exit_code is not None:
        payload["exit_code"] = exit_code
    if duration_ms is not None:
        payload["duration_ms"] = duration_ms
    run_log.append("APP_EXECUTION", **payload)


def log_row_count(run_log: 'RunLog', *, count_name: str, count: int,
                  subject: str = "", **fields: Any) -> None:
    """Append a ROW_COUNT record for run evidence."""
    run_log.append("ROW_COUNT", count_name=count_name, count=count,
        subject=subject, **fields,
    )


def log_validation_result(run_log: 'RunLog', *, validation_name: str, status: str,
                          message: str = "", **fields: Any) -> None:
    """Append a VALIDATION_RESULT record for run evidence."""
    run_log.append("VALIDATION_RESULT", validation_name=validation_name,
        status=status, message=message, **fields,
    )
