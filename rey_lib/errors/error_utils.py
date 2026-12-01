"""
Centralised error handling and generic exception definitions.

All exception catching, formatting, and escalation goes through this module.
No raw except blocks are permitted in any other module. Bare except without
logging and re-raising is forbidden everywhere.

App-specific exception classes must be defined in the application's own
error_utils.py and extend AppError from this module.

Public API
----------
AppError              Generic base exception — extend this in every project.
ConfigError           Raised on invalid or missing configuration.
DatabaseError         Raised when a database operation fails — connection, DDL, or DML.
StateError            Raised when a JSON state file cannot be read or written.
FtpConnectionError    Raised when an FTP connection cannot be established.
FtpDownloadError      Raised when a file download fails or is incomplete.
HttpTransportError    Raised when an HTTP request could not be sent or answered.
validate_path         Validate that a required path exists on disk.
validate_required     Validate that a required string value is non-empty.
"""

from __future__ import annotations

import re
import traceback
import uuid
from typing import Any

__all__ = [
    "AppError",
    "ConfigError",
    "DatabaseError",
    "StateError",
    "FtpConnectionError",
    "FtpDownloadError",
    "HttpTransportError",
    "build_error_record_payload",
    "build_process_failure_payload",
    "build_safe_error_payload",
    "redact_text",
    "validate_path",
    "validate_required",
]

_SECRET_ERROR_RE = re.compile(
    r"(?i)"
    r"("
    r"(password|passwd|secret|token|api[_-]?key|access[_-]?key|"
    r"credential|connection[_-]?string|private[_-]?key)"
    r"\s*[:=]\s*"
    r")"
    r"([^,\s;]+)"
)

_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")


def _redact_error_text(value: Any) -> str:
    """Return exception/log text with common secret shapes masked."""
    text = "" if value is None else str(value)
    text = _SECRET_ERROR_RE.sub(r"\1[REDACTED]", text)
    text = _BEARER_RE.sub(r"\1[REDACTED]", text)
    return text


def redact_text(value: Any) -> str:
    """Return text with common secret shapes masked (public secret-masking helper).

    Applies the same masking used for error/evidence diagnostic summaries so callers
    that stream live process output can sanitize each line with the identical rules,
    keeping redaction behavior single-sourced. Masks ``key: value`` / ``key=value``
    secret patterns (password/token/api-key/credential/connection-string/private-key)
    and bearer tokens.

    Parameters
    ----------
    value : Any
        The text (or value coerced to text) to sanitize.

    Returns
    -------
    str
        The text with secret-shaped substrings replaced by ``[REDACTED]``.
    """
    # Delegate to the shared internal masker so there is one source of truth for the
    # secret patterns.
    return _redact_error_text(value)


def _sanitize_error_value(value: Any) -> Any:
    """Return an error payload value with secret-like text and keys redacted."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if _SECRET_ERROR_RE.search(f"{key_text}="):
                sanitized[key_text] = "[REDACTED]"
            else:
                sanitized[key_text] = _sanitize_error_value(item)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_sanitize_error_value(item) for item in value]
    if isinstance(value, str):
        return _redact_error_text(value)
    return value


def _traceback_summary(lines: list[str], *, max_lines: int = 8) -> str:
    """Return a compact traceback summary from sanitized traceback lines."""
    if not lines:
        return ""
    selected = lines[-max_lines:]
    return "".join(selected).strip()


def _diagnostic_summary(value: Any, *, max_chars: int = 4000) -> str:
    """Return a bounded, sanitized diagnostic text summary."""
    text = _redact_error_text(value).strip()
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars].rstrip()}...[truncated]"


def build_error_record_payload(
    *,
    message: str,
    error_type: str = "",
    error_id: str = "",
    **fields: Any,
) -> dict[str, Any]:
    """Build the canonical sanitized ERROR payload; log_utils writes it.

    ``error_message`` carries the whole payload, because that is what the column
    is and what its readers expect: ``control.run_log.error_message`` is jsonb,
    and ``results_summary._failure_detail`` says a failure record "carries the
    whole canonical payload in the error_message column", ranking
    ``sanitized_exception``, ``error_message``, ``message`` and the tracebacks
    *within* that object.

    It held the message text instead. ``_serialise_jsonb`` passes a string
    through untouched, so Postgres parsed it as JSON and rejected any message
    beginning with a bare word -- ``invalid input syntax for type json ...
    Token "Expecting" is invalid`` -- and the record was dropped. The detail
    reader, meanwhile, saw a non-mapping and returned ``{}``: every failure
    record has been losing its evidence since the run log moved into the
    database.

    ``message`` stays flat and textual for the text column. The nested
    ``error_message`` is the rank-2 text field the detail reader looks for
    inside the payload; the outer one is the column.
    """
    safe_message = _redact_error_text(message)
    payload = {
        "error_id": str(error_id or uuid.uuid4()),
        "status": "failed",
        "error_type": _redact_error_text(error_type),
        "message": safe_message,
        "error_message": safe_message,
        **_sanitize_error_value(fields),
    }
    # Envelope and shared facts flat; everything else inside the object. A key
    # that is neither is rejected -- an ERROR record has no payload column, so
    # a caller field left beside error_message ("failure_reason",
    # "source_path") took the whole record down with it. error_id is not among
    # the shared facts: control.run_log has no such column, and _SHARED_FIELDS
    # names real columns rather than fields a caller finds convenient.
    return {
        "message": safe_message,
        "status": "failed",
        "error_message": payload,
    }


def build_process_failure_payload(
    *,
    message: str = "",
    error_type: str = "AppExecutionError",
    exit_code: int | None = None,
    stdout: Any = "",
    stderr: Any = "",
    stdout_summary: str = "",
    stderr_summary: str = "",
    **fields: Any,
) -> dict[str, Any]:
    """Build canonical sanitized ERROR payload fields for a failed process.

    This helper owns subprocess diagnostic interpretation: stdout/stderr are
    sanitized and bounded before being written to run logs.

    Returns the canonical fields, as ``build_safe_error_payload`` does. The
    sanitizing, the bounding and the composed message are all still this
    function's; making the record out of them is not.
    """
    safe_stdout = _diagnostic_summary(stdout_summary if stdout_summary else stdout)
    safe_stderr = _diagnostic_summary(stderr_summary if stderr_summary else stderr)
    detail = safe_stderr or safe_stdout
    if not message:
        message = (
            f"Application exited with code {exit_code}"
            if exit_code is not None else "Application execution failed"
        )
    if detail and message.startswith("Application exited with code"):
        message = f"{message}: {detail}"
    elif not detail and message.startswith("Application exited with code"):
        message = (
            f"{message} and did not emit stderr, stdout failure detail, "
            "exception detail, or canonical child ERROR evidence."
        )

    payload_fields = dict(fields)
    if exit_code is not None:
        payload_fields["exit_code"] = exit_code
    if safe_stdout:
        payload_fields["stdout_summary"] = safe_stdout
    if safe_stderr:
        payload_fields["stderr_summary"] = safe_stderr

    # The canonical fields, not a finished record -- the same shape
    # ``build_safe_error_payload`` answers with. Whoever writes them builds the
    # record once: ``log_error`` does, and a caller appending directly passes
    # these through ``build_error_record_payload`` itself. Returning a record
    # here meant ``log_error(**payload)`` ran the builder a second time over
    # its own output, and every reader of a summary had to know to unwrap it
    # first -- which two of them did not.
    return {"message": message, "error_type": error_type, **payload_fields}


def build_safe_error_payload(
    exc: BaseException,
    *,
    message: str = "",
    include_traceback: bool = True,
    **fields: Any,
) -> dict[str, Any]:
    """Build sanitized structured error fields for run-log evidence.

    error_utils owns exception interpretation, traceback shaping, and
    exception-text redaction. log_utils owns the event envelope.

    Returns the canonical *fields*, not a finished record. Whoever writes them
    builds the record once: ``log_error`` does, and a caller appending directly
    passes these through ``build_error_record_payload`` itself. Returning a
    finished record here meant ``log_error(**payload)`` ran the builder a second
    time over its own output, which nested the canonical object inside a fresh
    one -- so ``error_id`` sat two levels down and every field the first build
    had gathered sat three.
    """
    error_message = _redact_error_text(exc)
    payload: dict[str, Any] = {
        "error_type": type(exc).__name__,
        "message": _redact_error_text(message or error_message),
        "error_message": error_message,
        "sanitized_exception": error_message,
    }
    if include_traceback:
        lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
        sanitized_lines = [_redact_error_text(line) for line in lines]
        payload["sanitized_traceback"] = "".join(sanitized_lines).strip()
        payload["traceback_summary"] = _traceback_summary(sanitized_lines)
    payload.update(fields)
    return payload

# ---------------------------------------------------------------------------
# Generic exception hierarchy
# ---------------------------------------------------------------------------

class AppError(Exception):
    """
    Generic base exception for all rey_lib applications.

    Every project defines its own exception hierarchy by extending this class.
    This allows callers to catch all application errors at the base level while
    still being able to narrow to specific types when needed.

    Example
    -------
    # In your project's error_utils.py:
    from rey_lib.errors.error_utils import AppError

    class MyProjectError(AppError): ...
    class DataImportError(MyProjectError): ...
    """

    def report(self, context: str, *, source: str) -> None:
        """Log this error once at ERROR (backlog 703, rule 79).

        The only way an application failure becomes an ERROR record: AppError
        owns it, and nothing else calls a logger's error. The error travels as
        ``exc_info``, so the logging handler records its type and sanitizes
        its text; the message is ``context`` alone.

        Args:
            context: Operational context -- what was being done. Never this
                error's text.
            source: The caller's ``__name__``: where the failure was handled.
        """
        from rey_lib.logs import AppLogger  # noqa: PLC0415 -- errors loads no logging

        AppLogger(source)._error(context, exc_info=self)

class ConfigError(AppError):
    """Raised when configuration is invalid, missing, or cannot be loaded."""


class DatabaseError(AppError):
    """Database failure with safe log text and optional operator-only diagnostics.

    ``display_message`` is for the owning query's interactive result, never the
    exception text or persisted error evidence (#1780).
    """

    def __init__(self, *args: object, display_message: str | None = None,
                 cancelled: bool = False) -> None:
        super().__init__(*args)
        self.display_message = str(self) if display_message is None else display_message
        self.cancelled = cancelled


class UnsupportedDatabaseCapabilityError(DatabaseError):
    """Raised when a database provider lacks a requested DBAdapter capability."""


class StateError(AppError):
    """Raised when runtime state is invalid or contradicts an invariant.

    A JSON state file that cannot be read, parsed or written is one case; a
    received answer whose shape contradicts what the exchange guarantees -- a
    position-correlated HTTP answer whose length is not its batch's -- is
    another (backlog 813).
    """


class FtpConnectionError(AppError):
    """Raised when an FTP connection cannot be established or is unexpectedly lost."""


class FtpDownloadError(AppError):
    """Raised when a file download fails or is incomplete."""


class HttpTransportError(AppError):
    """Raised when an HTTP exchange fails.

    A request that could not be sent or got no response -- DNS, connect,
    timeout, protocol -- with the corehttp transport failure as its cause; or a
    final response outside 2xx once the caller's retry policy is exhausted
    (backlog 813). A provider's own answer inside a 2xx response is the
    caller's to interpret, not this error.
    """


class AuthenticationError(AppError):
    """Raised when an identity provider's answer does not authenticate (#1527).

    A discovery document whose issuer is not the provider's, an endpoint outside
    the provider's connection, a token response without an ID token, or an ID
    token that fails signature, issuer, audience, expiry or nonce validation.
    Never carries a token, a code or a secret in its message.
    """


# ---------------------------------------------------------------------------
# Input validation helpers
# ---------------------------------------------------------------------------

def validate_path(path: object, label: str, must_exist: bool = True) -> None:
    """
    Validate that a path value is non-None and, optionally, exists on disk.

    Parameters
    ----------
    path : object
        The path value to check. Expected to be a pathlib.Path or str.
    label : str
        Human-readable name for the path (used in error messages).
    must_exist : bool
        When True (default), raise if the path does not exist on disk.

    Raises
    ------
    ConfigError
        If path is None, empty, or does not exist when must_exist is True.
    """
    from pathlib import Path

    if not path:
        raise ConfigError(f"Required path '{label}' is not configured.")

    resolved = Path(str(path))

    if must_exist and not resolved.exists():
        raise ConfigError(
            f"Path '{label}' does not exist on disk: {resolved}"
        )


def validate_required(value: str, label: str) -> str:
    """
    Validate that a required string configuration value is non-empty.

    Parameters
    ----------
    value : str
        The string value to validate.
    label : str
        Human-readable name for the value (used in error messages).

    Returns
    -------
    str
        The validated value, stripped of surrounding whitespace.

    Raises
    ------
    ConfigError
        If the value is empty or whitespace-only.
    """
    stripped = value.strip() if value else ""
    if not stripped:
        raise ConfigError(
            f"Required configuration value '{label}' is missing or empty."
        )
    return stripped
