"""The logging writer: the one output of every built record, the control database.

A record is built once -- by ``LogRecordBuilder`` for an application log event,
or by ``RunLog`` for a typed run record -- and handed to ``LogWriter``, which
writes it through ``DatabaseLogWriter`` to ``control.run_log`` (#1946). There is
no file output: JSONL, ``both`` and the readable text log are retired, and the
database mints ``run_log_id`` when it inserts the row.

The self-persistence guard lives here too. The database output executes SQL,
and SQL execution is itself a logged event, so a record produced while a record
is being persisted would persist the record of its own write, without end.
Anything produced inside the guard is dropped from every output.

Backlog: logging.app_logger.s8_json_output_cleanup.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Iterator, Optional

__all__ = ["DatabaseLogWriter", "LogWriter", "build_log_writer"]


#: The columns a run-log row is written to, besides the one payload column its
#: record type selects. Envelope and shared facts only; ``timestamp`` and
#: ``run_timestamp`` are not columns -- the database stamps ``created_ts`` and the
#: run's launch stamp belongs to ``control.run_manifest``.
_ROW_COLUMNS: tuple[str, ...] = (
    "run_id", "parent_run_log_id", "nest_level", "record_type", "record_group",
    "record_subgroup", "message", "app", "workflow_name", "pipeline_name",
    "step_id", "step_name", "step_sequence", "correlation_id", "parent_run_id",
    "subject_type", "subject_id", "subject_name", "pipeline_id", "workflow_id",
    "record_schema_version", "status", "path", "file_id",
    "source_name", "checksum_sha256", "size_bytes", "exists", "modified_at",
    "error_message",
)


def _encoded(value: Any) -> Any:
    """A record value as the record encoding writes it, ready to bind as jsonb.

    The one encoding of a record (``render_jsonl_line``), read back as values:
    a value that is not JSON-native is stringified rather than refused, so the
    record is never lost to the driver's encoder.
    """
    from rey_lib.files.primitive_file_io import render_jsonl_line

    return json.loads(render_jsonl_line(value))


class DatabaseLogWriter:
    """The database output: one ``control.run_log`` row per record.

    ``control.run_log`` is a governed control table, written through its
    governed routine: the record is translated into its row and handed to
    ``Control.write_run_log_record`` (``control.p_run_log_ins``, SECURITY
    DEFINER), which inserts it, attaches the open batch step and returns the
    ``run_log_id`` the database generated. It resolves no connection and runs
    no statement of its own.

    Args:
        control: The launch Control the rows are written through, handed over
            by whoever assembled the writer. Referenced, not owned.
    """

    def __init__(self, control: Any) -> None:
        self._control = control

    def row(self, record: dict[str, Any]) -> dict[str, Any]:
        """Translate one record into its ``control.run_log`` row.

        A record's contents divide three ways, and nothing is written twice:

        * the envelope, each with its own column
        * the shared facts -- status, path, the governed file, its size and
          checksum -- which any record type may state and which are columns
          because they are queried across types
        * whatever is left, which is that record type's own structure and goes
          into the one jsonb column ``record_type`` selects

        A record type with nothing left writes no payload at all. There is no
        generic bucket: a key arriving for a record type with no payload column
        is refused rather than dropped somewhere unqueryable. A column the
        record does not state is not written, and is NULL.

        Raises:
            DataStructureError: When a record type with no payload column
                carries fields that belong in one.
        """
        from rey_lib.logs.jsonl_handler import SENSITIVE_FIELD
        from rey_lib.logs.run_log import (
            _ENVELOPE_FIELDS, _SHARED_FIELDS, TYPE_PAYLOAD_COLUMNS,
        )

        record_type = str(record.get("record_type") or "")
        payload = {key: value for key, value in record.items()
                   if key not in _ENVELOPE_FIELDS and key not in _SHARED_FIELDS}
        payload_column = TYPE_PAYLOAD_COLUMNS.get(record_type.upper())
        if payload and payload_column is None:
            from rey_lib.data.errors import DataStructureError  # noqa: PLC0415 -- import cycle
            raise DataStructureError(
                f"{record_type} records have no typed payload column, but "
                f"{sorted(payload)} was supplied. Either the value is a shared "
                "fact with a column of its own, or this record type needs a "
                "payload column declared in TYPE_PAYLOAD_COLUMNS."
            )
        row = {column: record.get(column) for column in _ROW_COLUMNS}
        row["record_type"] = record_type
        row["record_group"] = str(record.get("record_group") or "")
        # As given: an empty message is a value, not an absent one.
        row["message"] = record.get("message")
        row["nest_level"] = int(record["nest_level"])
        row["record_schema_version"] = int(record["record_schema_version"])
        # The producing application declares sensitivity, because it knows the
        # content; this writer enforces that declaration, and a record that
        # declares none is written as sensitive (#1938) -- never as NULL or false.
        declared = record.get(SENSITIVE_FIELD)
        row["contains_sensitive_data"] = True if declared is None else bool(declared)
        # The jsonb columns hold what the record encoding writes (#1945): the
        # driver's own encoder refuses a value that is not JSON-native, which
        # would lose the whole record, where render_jsonl_line stringifies it.
        if isinstance(row.get("error_message"), (dict, list)):
            row["error_message"] = _encoded(row["error_message"])
        if payload:
            row[payload_column] = _encoded(payload)
        return {column: value for column, value in row.items() if value is not None}

    def write(self, record: dict[str, Any]) -> Any:
        """Write one record as a ``control.run_log`` row; the ``run_log_id`` it was given.

        Raises:
            ConfigError: When no Control was handed to this writer.
        """
        from rey_lib.errors.error_utils import ConfigError
        from rey_lib.logs.run_log import TYPE_PAYLOAD_COLUMNS

        if self._control is None:
            raise ConfigError(
                "run_store selects the control database but no Control was handed "
                "to the database output."
            )
        row = self.row(record)
        return self._control.write_run_log_record(
            **{column: row.get(column) for column in _ROW_COLUMNS},
            contains_sensitive_data=row.get("contains_sensitive_data"),
            payloads={column: row.get(column) for column in TYPE_PAYLOAD_COLUMNS.values()},
            required=True,
        )


class LogWriter:
    """Writes each built record to the control database.

    Args:
        database: The database output, ``control.run_log`` through the launch
            Control.
    """

    def __init__(self, database: DatabaseLogWriter) -> None:
        self._database = database
        self._persisting = False

    @property
    def persisting(self) -> bool:
        """Whether a record is being persisted now; records produced meanwhile are dropped."""
        return self._persisting

    @contextmanager
    def persistence(self) -> Iterator[None]:
        """Mark a block as the logging output's own persistence work.

        The database output executes SQL, and SQL execution is a logged event,
        so a call made on the output's behalf produces records while it runs.
        Those are not run evidence -- they describe the log writing, not the
        application working -- and persisting them would call the database to
        record the call that was recording something, without end. A record
        produced inside this block is not written anywhere.
        """
        outer = self._persisting
        self._persisting = True
        try:
            yield
        finally:
            self._persisting = outer

    def write(self, record: dict[str, Any]) -> Optional[int]:
        """Write one built record to the control database.

        Args:
            record: The record as built; the database keeps it whole.

        Returns:
            The ``run_log_id`` the database minted, or None when the record was
            produced inside the guard.

        Raises:
            Whatever the database output raises. The caller decides how a failed
            write is reported; logging must not mask execution.
        """
        if self._persisting:
            return None
        with self.persistence():
            run_log_id = self._database.write(record)
        record["run_log_id"] = run_log_id
        return run_log_id

    def write_database(self, record: dict[str, Any]) -> Optional[int]:
        """Write one built record of ANOTHER run than this writer's; the id it minted.

        Evidence stamped with another run's identity (#1305) goes to the control
        database, the one output every process shares. Unlike ``write``, the
        minted id is not stamped on the record.
        """
        if self._persisting:
            return None
        with self.persistence():
            return self._database.write(record)


def build_log_writer(ctx: Any, operation: str = "app") -> LogWriter:
    """Assemble the process's logging writer from resolved configuration.

    Called by the launch boundary, which already holds the run identity and
    the launch Control, and by the frozen trade_analyzer's configuration
    points. The result is handed to ``AppLogger._configure``; AppLogger knows
    nothing about which outputs it holds.

    Args:
        ctx: The launch context, with run identity established.
        operation: The operation the process starts. The database output does
            not depend on it; the parameter is the callers' existing signature.

    Raises:
        ConfigError: When ``logging.run_store`` names anything but ``db``, or the
            launch has no Control to write ``control.run_log`` through.
    """
    from rey_lib.logs.run_store import validate_run_store

    validate_run_store(ctx)
    # The launch Control: control.run_log is written through its governed routine.
    control = getattr(ctx, "shared_control", None)
    if control is None:
        from rey_lib.errors.error_utils import ConfigError

        raise ConfigError(
            "The run log is written to control.run_log, but this launch has no "
            "Control to write it through."
        )
    return LogWriter(DatabaseLogWriter(control))
