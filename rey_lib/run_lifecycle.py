"""Shared run lifecycle helpers for app-level operations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

__all__ = ["run_app_operation"]


def run_app_operation(
    ctx: Any,
    run_log,
    operation: str,
    func: Any,
    *,
    settings: Mapping[str, Any] | None = None,
) -> Any:
    """Run one app command inside the shared append-only run lifecycle.

    Applications supply only the operation name, context, and callable. This
    helper owns the run-log lifecycle and re-raises callable exceptions so the
    caller's existing exit-code behavior remains unchanged.

    Args:
        ctx: Application context.
        run_log: The run's evidence recorder.
        operation: What this app was asked to do.
        func: The command body.
        settings: **What the run was invoked with**, recorded on RUN_START.

            A run that fails before it does anything otherwise records only
            that an operation failed and why -- and never what it was ASKED
            to do. A refusal like "--table names a destination with no way to
            reach it" is diagnosable from the settings and unreadable without
            them, because the reader cannot see that --connection was empty.

            The CALLER decides what to pass, because only it knows which of
            its options are worth recording and which carry nothing. Nothing
            here inspects them; they are recorded as given.

            Absent records exactly what was recorded before, so an app that
            passes none is unchanged.

    Returns:
        Whatever ``func`` returned.
    """
    from rey_lib.config.config_utils import record_config_file_references
    from rey_lib.errors.error_utils import AppError, build_safe_error_payload
    from rey_lib.logs.log_utils import (
        bind_run,
        clear_run,
        log_run_complete,
        log_run_start,
        log_step_failure,
    )

    # App semantic base (SGC_Rey_Log_Nest_Level_Phase_1). The shared app boundary,
    # so every app establishes level 3 here regardless of how it was invoked.
    run_log.set_nest_level("app")
    # Recorded BEFORE the body runs, so a command that refuses its own
    # arguments still says what those arguments were.
    requested_by = _requested_by(ctx)
    log_run_start(run_log, operation=operation,
                  **({"settings": dict(settings)} if settings else {}),
                  **({"requested_by": requested_by} if requested_by else {}))
    bind_run(run_log)
    record_config_file_references(ctx, run_log)
    try:
        result = func()
    except Exception as exc:
        error_payload = build_safe_error_payload(
            exc,
            message=f"app operation '{operation}' failed",
            failed_step_id=operation,
            failed_step_name=operation,
        )
        failure_message = str(error_payload.get("message") or str(exc))
        # Propagated (raised below), so not reported here: the AppError
        # boundary in app_runtime reports it once (rule 79). The run records
        # below are lifecycle evidence, not the ERROR record.
        failure_id = log_step_failure(run_log, **error_payload)
        # Ownership-return (SGC_Rey_Log_Hierarchy_Shared_Run_State_Correction): the app
        # may have descended into workflow/analysis/other deeper scopes that left the
        # shared hierarchy deeper than the app base. Reassert app ownership before
        # RUN_COMPLETE so completion is emitted at the app level.
        run_log.set_nest_level("app")
        log_run_complete(run_log,
            "failed",
            message=failure_message,
            failure_record_id=failure_id,
            failed_step_id=operation,
            failed_step_name=operation,
            failure_message=failure_message,
        )
        raise
    else:
        if _is_failed_result(result):
            # The run's terminal status. An app that reports failure by exit
            # code leaves its runtime block normally, so a status decided from
            # exceptions alone recorded that run as SUCCEEDED.
            object.__setattr__(ctx, "run_failed", True)
            failure_message = (
                f"app operation '{operation}' returned nonzero result {result}."
            )
            # Handled -- the result is returned -- so reported here (rule 79).
            AppError(failure_message).report(f"app operation '{operation}'", source=__name__)
            failure_id = log_step_failure(run_log,
                failed_step_id=operation,
                failed_step_name=operation,
                message=failure_message,
                error_type="AppOperationFailed",
                result=result,
            )
            # Ownership-return: reassert app ownership before RUN_COMPLETE.
            run_log.set_nest_level("app")
            log_run_complete(run_log,
                "failed",
                message=failure_message,
                failure_record_id=failure_id,
                failed_step_id=operation,
                failed_step_name=operation,
                failure_message=failure_message,
            )
            return result
        # Ownership-return: reassert app ownership before RUN_COMPLETE.
        run_log.set_nest_level("app")
        log_run_complete(run_log, "success")
        return result
    finally:
        # A nested operation does not close its shared log. RunLog.close owns
        # the automatic summary at the outer runtime's completion boundary.
        clear_run()


def _requested_by(ctx: Any) -> dict[str, str] | None:
    """The signed-in human who requested this run, as RUN_START records it (#1587 R9).

    The login and issuer of the credential the connection owner holds for the
    context's database identity -- the one the BFF presents for a session and a
    launched application receives over its channel. The application that executes
    the run is the run's own app; the requester is recorded beside it, never in
    its place. None where the context names no signed-in user or none is held.
    """
    from rey_lib.db.connection import DATABASE_IDENTITY_ATTR, connection_owner

    identity = str(getattr(ctx, DATABASE_IDENTITY_ATTR, "") or "")
    if not identity:
        return None
    held: list[Any] = []
    connection_owner().watch(identity, held.append)()
    credential = held[0] if held else None
    if credential is None:
        return None
    return {"login": credential.login, "issuer": credential.issuer}


def _is_failed_result(result: Any) -> bool:
    """Return whether a callable result represents a failed app exit code."""
    return isinstance(result, int) and not isinstance(result, bool) and result != 0
