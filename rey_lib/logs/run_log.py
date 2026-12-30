"""The run log, as its owner.

``RunLog`` owns a run's typed records: the identity every record carries, the
mutable execution state that identity changes with, which records are
structural, the nesting, and the lifecycle. It takes no application context
and reads none — everything it needs it holds, and everything that changes it
changes through its own methods.

It decides no output. A record it builds goes to the logging writer
(``rey_lib.logs.log_writer.LogWriter``), which writes it to the outputs
``logging.run_store`` selects; the common run envelope is built by
``LogRecordBuilder`` (backlog logging.app_logger.s8_json_output_cleanup).

That is the distinction from the three attempts before it. A class constructed
with ``ctx`` and reading fields off it per record is a namespace around
functions: ``record_parenting``, ``nest_level`` and ``run_state`` still worked
afterwards, so no ownership had moved. Here their state is this object's, and
they are deleted.

Mutable, not snapshot
---------------------
Lineage and the current step are set *during* a run, not at construction. They
are held here and changed through ``bind_lineage``, ``bind_step`` and the
nesting methods, so there is one mutation path rather than a context that
anything can write to.

Sequencing is unchanged
-----------------------
The record sequence remains backed by the companion state file, read and
written per record. That file is how a pipeline step in a separate process
continues its parent's sequence, which is proven and required. Its allocation
is also unsynchronised, which is proven and *not* fixed here: this migration
transfers ownership, and an atomic-allocation redesign riding along inside it
would be a behaviour change hidden in a refactor. The recorded xfail in
``test_run_log_writer_concurrency`` stays the contract for that defect.
"""

from __future__ import annotations

import time
import hashlib
import json
import re

from rey_lib.logs.jsonl_handler import SENSITIVE_FIELD
from rey_lib.logs.phase_timeline import PhaseTimeline
from rey_lib.logs import results_summary

from pathlib import Path
from typing import Any, Mapping, Optional
from rey_lib.errors.error_utils import AppError, ConfigError

from rey_lib.logs.record_enrichment import (
    EXECUTION_RECORD_TYPES, RUN_RESULT_RECORD_TYPES,
)

__all__ = ["RunLog", "RunLogRecord"]

_MIN_LEVEL = 0

#: Semantic nesting bases, unchanged from nest_level.
SEMANTIC_BASES: dict[str, int] = {
    "pipeline": 1,
    "pipeline_step": 2,
    "app": 3,
    "workflow": 4,
    "workflow_step": 5,
}

#: What the writer stamps on every record, and therefore what has a column.
#:
#: Read against ``_record`` and ``append``: anything here is passed to the
#: control writer by name, and everything else in a record is what the caller
#: supplied for that record type. Only fields with a column belong here: a field
#: without one (``timestamp``, ``run_timestamp``, ``pipeline_run_id``,
#: ``workflow_run_id``) is kept in the record's payload, so no field of the
#: record is left without a destination (#1945, #1960).
_ENVELOPE_FIELDS: frozenset[str] = frozenset({
    "record_type", "record_group", "record_subgroup", "message",
    "run_id", "record_schema_version",
    "app", "workflow_name", "pipeline_name",
    "step_id", "step_name", "step_sequence", "correlation_id",
    "parent_run_id", "subject_type", "subject_id", "subject_name",
    "pipeline_id", "workflow_id",
    "run_log_id", "parent_run_log_id", "nest_level",
})

#: Facts any record type may state, each with a column of its own.
#:
#: These are not stamped on every record -- a record states them when it has
#: them -- but they are shared and queried across record types, so they are
#: columns rather than something buried in a per-type payload.
_SHARED_FIELDS: frozenset[str] = frozenset({
    "status", "path", "file_id", "source_name", "checksum_sha256",
    "size_bytes", "exists", "modified_at",
    # The failure object. A failure is the one thing a reader queries for.
    "error_message",
    # What a record says about its own content. A shared fact rather than a
    # payload key: an access control asks it of every record type at once, and
    # a key buried in whichever jsonb column a type happens to use could not be
    # asked that way.
    SENSITIVE_FIELD,
})

#: record type -> the one jsonb column that may carry its structure.
#:
#: Every record type this estate writes appears here, ERROR and STEP_FAILURE
#: included (#1958): their ``error_message`` object is a shared field with its
#: own column, and their other fields are their payload like any type's. A
#: record type missing from this map cannot be persisted, which is deliberate:
#: the alternative is a generic bucket, and a generic bucket is what this
#: replaced.
#:
#: Generated from the same scan that generated the table, so the schema and
#: this map describe one vocabulary.
#:
#: Public because a reader needs the same answer as the writer: which column
#: holds this record type's payload. A reader that kept its own copy would be a
#: second vocabulary, and the two would drift the first time a record type was
#: added here alone.
TYPE_PAYLOAD_COLUMNS: dict[str, str] = {
    "APP_EXECUTION": "app_execution",
    "ARTIFACT_REFERENCE": "artifact_reference",
    "CONFIG_FILE_MANIFEST": "config_file_manifest",
    "CONFIG_FILE_REFERENCE": "config_file_reference",
    "ERROR": "error",
    "EXECUTION_PLAN": "execution_plan",
    "FILE_OPERATION": "file_operation",
    "INFO": "info",
    "INPUT_DISCOVERED": "input_discovered",
    "INPUT_FILE_REFERENCE": "input_file_reference",
    "LLM_ANALYSIS_FAILURE": "llm_analysis_failure",
    "LLM_ANALYSIS_PACKAGE": "llm_analysis_package",
    "LLM_ANALYSIS_RESULT": "llm_analysis_result",
    "LLM_CONTEXT": "llm_context",
    "LLM_CONTRACT": "llm_contract",
    "LLM_EVALUATION_PAYLOAD": "llm_evaluation_payload",
    "LLM_EVALUATION_RUN": "llm_evaluation_run",
    "LLM_INTERPRETATION": "llm_interpretation",
    "LLM_PACKAGE": "llm_package",
    "RESULTS_SUMMARY": "results_summary",
    "ROW_COUNT": "row_count",
    "RUN_COMPLETE": "run_complete",
    "RUN_PHASES": "run_phases",
    "RUN_START": "run_start",
    "RUN_SUMMARY": "run_summary",
    "SOURCE_FILE_CLASSIFICATION": "source_file_classification",
    "SOURCE_FILE_CLASSIFICATION_DELETION": "source_file_classification_deletion",
    "SOURCE_FILE_INVENTORY": "source_file_inventory",
    "SOURCE_FILE_MUTATION": "source_file_mutation",
    "SOURCE_FILE_PROFILE": "source_file_profile",
    "SOURCE_FILE_ROLLBACK": "source_file_rollback",
    "SQL_EXECUTION": "sql_execution",
    "STEP_END": "step_end",
    "STEP_FAILURE": "step_failure",
    "STEP_START": "step_start",
    "VALIDATION_RESULT": "validation_result",
    "WARNING": "warning",
}

def payload_column(record_type: str) -> str | None:
    """Return the column that holds one record type's payload, for a reader.

    The writer's answer, stated once: the column TYPE_PAYLOAD_COLUMNS names.
    None for a type that carries no payload.

    Args:
        record_type: The record's type, in any case.

    Returns:
        The column name, or None.
    """
    return TYPE_PAYLOAD_COLUMNS.get(str(record_type or "").upper())


class RunLogRecord:
    """One persisted run-log record, and the owner of what it means once read.

    Control retrieves the row (``Control.run_log_record``); what the row means
    is this object's. Its payload is read where the writer put it -- the column
    ``payload_column`` names for its type -- so no reader holds the record type
    to column mapping, and a reader and the writer cannot disagree about where a
    payload lives. The rest of the row is the envelope, the run it belongs to,
    and a column for every other record type, all empty here.
    """

    def __init__(self, row: Mapping[str, Any]) -> None:
        """Hold one row exactly as the control database answered it.

        Args:
            row: The persisted record, whole (``Control.run_log_record``).
        """
        self._row: dict[str, Any] = dict(row)

    def __repr__(self) -> str:
        return f"RunLogRecord({self.record_type or 'typeless'})"

    @property
    def record_type(self) -> str:
        """The record's type, as the writer names it."""
        return str(self._row.get("record_type") or "").upper()

    @property
    def carries_payload(self) -> bool:
        """Whether a record of this type has a payload of its own at all."""
        return payload_column(self.record_type) is not None

    def payload(self) -> Any:
        """The record's own payload, or None when it has none.

        None both for a type that carries no payload and for a record whose
        payload column is empty; ``carries_payload`` tells the two apart.
        """
        column = payload_column(self.record_type)
        return None if column is None else self._row.get(column)

    def record(self) -> dict[str, Any]:
        """The record as it was built, reconstructed from its row (#1945).

        The inverse of ``DatabaseLogWriter.row``: each envelope and shared field
        the row states, then the payload column's keys back at the top level,
        for every record type (a failure record's ``error_message`` object is a
        shared field and stays the object it was written as).
        ``nest_level`` and ``parent_run_log_id`` are stamped on every built
        record, so they are kept when null; any other column that is null was
        not stated. The run's own columns and the other record types' payload
        columns are not part of the record.

        Returns:
            The record, keyed as the writer received it.
        """
        built: dict[str, Any] = {
            key: self._row[key] for key in _ENVELOPE_FIELDS | _SHARED_FIELDS
            if self._row.get(key) is not None
        }
        built["nest_level"] = self._row.get("nest_level")
        built["parent_run_log_id"] = self._row.get("parent_run_log_id")
        payload = self.payload()
        if isinstance(payload, Mapping):
            built.update(payload)
        return built

#: The canonical run lineage every durable record carries.
LINEAGE_FIELDS: tuple[str, ...] = (
    "parent_run_id", "subject_type", "subject_id", "subject_name",
)

#: Domain metadata, classified separately from lineage.
DOMAIN_FIELDS: tuple[str, ...] = (
    "pipeline_run_id", "workflow_run_id", "pipeline_id", "workflow_id",
)



_SECRET_KEY_RE = re.compile(
    r"(secret|password|passwd|token|api[_-]?key|access[_-]?key|"
    r"credential|connection[_-]?string|private[_-]?key)",
    re.IGNORECASE,
)

_RUN_EXECUTION_TYPES = {
    "RUN_START",
    "STEP_START",
    "STEP_END",
    "INFO",
    "WARNING",
    "ERROR",
    "RUN_COMPLETE",
    # Moving a file is something the run did, so it belongs to the audit trail
    # of what happened as much as to the file-centric view of what was touched.
    # It is named here because its record_group is `files`: the group says
    # which kind of evidence a record is, and this set says what execution is,
    # so a record that is both is in both. Named by type rather than given a
    # second group -- one record has one group.
    "FILE_OPERATION",
}

_RUN_RESULT_TYPES = {
    "RUN_SUMMARY",
    "EMAIL_SUMMARY",
    "LLM_ANALYSIS_PACKAGE",
    "LLM_ANALYSIS_RESULT",
    # Per-analysis LLM evidence, recognized by type so it is projected into the
    # results section and correlatable to its analysis even when a caller does not
    # set record_group (SGC_Rey_Lib_Canonical_LLM_Package_And_Contract_Evidence).
    "LLM_CONTRACT",
    "LLM_CONTEXT",
}

_ARTIFACT_CREATE_EVENTS = {
    "created",
    "generated",
    "written",
    "exported",
    "reported",
}

_ARTIFACT_IGNORE_EVENTS = {
    "moved",
    "copied",
    "renamed",
    "read",
    "touched",
    "deleted",
}

_MOVE_OPERATIONS = {
    "move", "moved", "copy", "copied", "rename", "renamed",
    "archive", "archived", "redact", "redacted",
}

_APP_TO_PRODUCER = {
    # A record data_engine wrote with no producer of its own; one it declared,
    # redactor included, is kept as declared.
    "data_engine": "loader",
    # Read-only, for persisted logs the retired applications wrote (history).
    "file_operator": "redactor",
    # Read-only compatibility for persisted logs written before the app rename.
    "file_redactor": "redactor",
    "rey_loader": "loader",
    "rey_analyzer": "analyzer",
    "rey_messaging": "messaging",
    "rey_console": "console",
    "pipeline_coordinator": "pipeline_coordinator",
}

_LINK_FIELDS = (
    "path", "source_path", "target_path", "destination_path",
    "current_path", "artifact_id", "correlation_id",
)

class RunLogIdentityError(AppError):
    """A run log cannot be identified because a record carries no run identity.

    Every durable run record carries a ``run_id``. One that does not is
    malformed, and is reported rather than tolerated: reading it as history from
    before identity was stamped would let a broken writer pass silently for as
    long as nobody noticed the runs were missing from the tree.
    """

_FILE_OP_ACTION_SPECS: tuple[tuple[str, str], ...] = (
    ("view", "can_open"),
    ("open_external", "can_open"),
    ("copy_path", "can_copy_path"),
)

class RunLog:
    """One run's durable record writer, and the owner of its state."""

    def __init__(
        self,
        *,
        phase_started: float | None = None,
        app: str,
        run_id: str,
        run_timestamp: str,
        writer: Any,
        builder: Any,
        control: Any = None,
        new_batch: bool = True,
        workflow: Optional[str] = None,
        pipeline: Optional[str] = None,
        lineage: Optional[dict[str, str]] = None,
    ) -> None:
        """Hold everything a record needs. No application context is taken.

        Parameters
        ----------
        app : str
            The owning application, written as the record's ``app``.
        run_id, run_timestamp : str
            Execution identity, established at the launch boundary through
            ``rey_lib.run`` and passed in. Never created here.
        writer : LogWriter
            The process's logging writer. Every record built here is handed to
            it; it alone selects the outputs.
        builder : LogRecordBuilder
            Builds the common run envelope of each record.
        control : Any, optional
            The Control the run's steps are opened and closed on. Referenced,
            not owned: the runtime owns its lifecycle because it also serves
            artifacts, contracts and config snapshots.
        workflow, pipeline : str, optional
            Starting values. Both change during a run through their bind methods.
        lineage : dict, optional
            Starting lineage and domain values, changed through ``bind_lineage``.
        """
        # No manufactured default: a run log with no app stamps no app field.
        self.app = str(app or "")
        # Held as given. It is the manifest's integer key, and a string copy
        # of it would be a second representation of the one value -- the
        # records would then disagree with the context they came from.
        self.run_id = run_id
        self.run_timestamp = str(run_timestamp)
        self.writer = writer
        self._builder = builder
        # Launch states whether this execution starts a batch or continues one.
        # Held here and never inferred: deciding from whether batch_id happens
        # to be set would make a leftover value silently mean "reuse", which is
        # how an execution joins a batch it has nothing to do with.
        self.new_batch = bool(new_batch)
        self.control = control
        if control is not None:
            # Control is subordinate: the SQL it runs on this run's behalf is
            # recorded through this run log, so it is told which run log it
            # serves rather than finding one.
            control.run_log = self

        self._workflow = workflow
        self._pipeline = pipeline
        self._step_name: Optional[str] = None
        self._pipeline_step_name: Optional[str] = None
        self._lineage: dict[str, str] = dict(lineage or {})
        # The nesting state, owned here for the life of the object.
        #
        # It was a JSON file beside the log, because the identities in it were
        # file-local and had to survive a process. They are database keys now:
        # control.run_log owns identity and parentage durably, and this is only
        # the cursor into it while the run is executing.
        self._current_nest_level = 0
        self._parent_level = 0
        self._minimum_nest_level = 1
        #: The row every record written now is a child of. None at the root.
        self._current_parent_run_log_id: Optional[int] = None
        #: nest level -> the run_log_id of the record that opened that level.
        self._level_anchors: dict[int, Optional[int]] = {}
        self._closed = False
        #: The run's phases, as a contiguous partition of its elapsed time.
        #:
        #: Built once, here, and never replaced: every participant already
        #: holds this object -- the coordinator that runs the steps, and the
        #: log processing that follows them -- so one run has one timeline for
        #: its whole life. A second, even briefly, would make correctness
        #: depend on nobody marking in the gap between them.
        #:
        #: ``phase_started`` is the runtime boundary, captured before context
        #: composition and carried in. Without it the partition would begin
        #: wherever this object happened to be built, which is after the work
        #: it is meant to account for. The launch path always supplies it; a
        #: caller that does not is measuring from construction and says so by
        #: omission.
        self.phases = PhaseTimeline(
            started=time.monotonic() if phase_started is None else phase_started,
            phase="bootstrap",
        )

    def __repr__(self) -> str:
        return f"<RunLog {self.app} {self.run_id}>"

    # -- identity ------------------------------------------------------------

    @property
    def lineage(self) -> dict[str, str]:
        """A copy of the current lineage; mutate through bind_lineage."""
        return dict(self._lineage)

    # -- state transitions ---------------------------------------------------

    def bind_step(self, step_name: Optional[str] = None,
                  pipeline_step_name: Optional[str] = None) -> None:
        """Set the step context later records carry."""
        if step_name is not None:
            self._step_name = str(step_name) or None
        if pipeline_step_name is not None:
            self._pipeline_step_name = str(pipeline_step_name) or None

    def clear_step(self) -> None:
        """Drop the step context; later records belong to the run again."""
        self._step_name = None
        self._pipeline_step_name = None

    def bind_lineage(self, **values: Any) -> None:
        """Merge lineage and domain values. Absent values are left untouched."""
        for key, value in values.items():
            if value:
                self._lineage[key] = str(value)

    def clear_lineage(self) -> None:
        """Drop the bound lineage."""
        self._lineage.clear()

    def set_nest_level(self, semantic: str) -> int:
        """Establish a semantic base, or take a relative step.

        Ported unchanged from ``nest_level.set_nest_level``: a set always starts
        a new named scope, clearing the anchor at that level and below, so the
        first record written afterwards anchors it.
        """
        if semantic == "next":
            level = max(self._minimum_nest_level, _MIN_LEVEL)
            self._on_level_next(level)
            self._current_nest_level = level
            return level
        if semantic == "sibling":
            level = max(self._current_nest_level, _MIN_LEVEL)
            self._on_level_next(level)
            self._current_nest_level = level
            return level
        if semantic not in SEMANTIC_BASES:
            raise ConfigError(
                f"Unknown semantic nest level: {semantic!r}. "
                f"Known bases: {sorted(SEMANTIC_BASES)}; relative operations: "
                "'next', 'sibling'."
            )
        level = SEMANTIC_BASES[semantic]
        self._on_level_set(level)
        self._current_nest_level = level
        return level

    def enter_phase(self, phase: str) -> None:
        """Close the run's active phase and open ``phase`` at the same instant.

        A method rather than reaching through to the timeline, for the reason
        every other run-log capability is one: callers hold a run log, not its
        internals, and a caller that walked into ``run_log.phases`` would be
        coupled to how this object records time rather than to the fact that it
        does. It also keeps the estate's test stubs working -- they absorb
        method calls, and an attribute holding an object is not one.

        Args:
            phase: The phase being entered.
        """
        self.phases.enter(phase)

    def nest_level(self) -> int:
        """The nesting level records are currently written at."""
        return self._current_nest_level

    def enter(self) -> int:
        """Descend the relative child hierarchy beneath the established base.

        The first descent lands on ``minimum_nest_level`` (base + 1), so a
        descent from the base cannot land on the base itself.
        """
        current = self._current_nest_level
        level = max(current + 1, self._minimum_nest_level)
        self._on_level_next(level)
        self._current_nest_level = level
        return level

    def exit(self) -> int:
        """Return upward within the relative hierarchy owned by the current base.

        Never rises above ``minimum_nest_level`` and never moves deeper, so
        calling it on the base leaves the level unchanged.
        """
        current = self._current_nest_level
        floor = max(self._minimum_nest_level, _MIN_LEVEL)
        level = min(current, max(current - 1, floor))
        self._on_level_previous(level)
        self._current_nest_level = level
        return level

    # -- anchors: ported from record_parenting ------------------------------

    @staticmethod
    def _largest_anchor_below(anchors: dict, target: int) -> Optional[int]:
        """The anchor at the largest anchored level strictly below ``target``.

        None when nothing is anchored above it: the record is a root, and its
        ``parent_run_log_id`` is NULL. There is no synthetic root row to point
        at, because a parent is now an actual row.
        """
        lower = [level for level in anchors if int(level) < target]
        if not lower:
            return None
        return anchors[max(lower, key=int)]

    @staticmethod
    def _clear_from(anchors: dict, level: int) -> None:
        """Remove the anchor at ``level`` and every deeper one, in place."""
        for key in [k for k in list(anchors) if int(k) >= level]:
            del anchors[key]

    @staticmethod
    def _clear_deeper_than(anchors: dict, level: int) -> None:
        """Remove every anchor deeper than ``level``, keeping ``level`` itself."""
        for key in [k for k in list(anchors) if int(k) > level]:
            del anchors[key]

    def _on_level_set(self, new_level: int) -> None:
        """A semantic base set starts a new named scope at ``new_level``."""
        self._clear_from(self._level_anchors, new_level)
        self._parent_level = new_level
        self._minimum_nest_level = new_level + 1
        self._current_parent_run_log_id = self._largest_anchor_below(
            self._level_anchors, new_level)

    def _on_level_next(self, new_level: int) -> None:
        """A descent enters an unnamed relative child level fresh."""
        self._clear_from(self._level_anchors, new_level)
        self._current_parent_run_log_id = self._largest_anchor_below(
            self._level_anchors, new_level)

    def _on_level_previous(self, new_level: int) -> None:
        """A return keeps the anchor at ``new_level`` and clears deeper ones."""
        self._clear_deeper_than(self._level_anchors, new_level)
        self._current_parent_run_log_id = self._largest_anchor_below(
            self._level_anchors, new_level)

    # -- the log itself ------------------------------------------------------


    def run_fields(self, run: Any = None) -> dict[str, Any]:
        """This run's context for a record built now: identity, names, lineage, nesting.

        ``run`` is the step Run the record belongs to (#1989): its own logging
        position is used, not this log's process-level one. None for a
        process-level record.
        """
        fields: dict[str, Any] = {
            "run_id": self.run_id,
            "run_timestamp": self.run_timestamp,
            "lineage": {key: self._lineage.get(key)
                        for key in (*LINEAGE_FIELDS, *DOMAIN_FIELDS)},
            "nest_level": (self._current_nest_level if run is None
                           else run.log_nest_level),
            "parent_run_log_id": (self._current_parent_run_log_id if run is None
                                  else run.log_parent_run_log_id),
        }
        if self.app:
            fields["app"] = self.app
        if self._workflow:
            fields["workflow_name"] = self._workflow
        if self._pipeline:
            fields["pipeline_name"] = self._pipeline
        return fields

    def recorded(self, nest_level: int, run_log_id: Optional[int]) -> None:
        """Note that a record at ``nest_level`` was written as ``run_log_id``.

        The first record written at a level anchors it: later records one level
        deeper take it as their parent.
        """
        if nest_level not in self._level_anchors:
            self._level_anchors[nest_level] = run_log_id

    def records(self) -> list[dict[str, Any]]:
        """This log's records, read from the control database; empty without a Control.

        The database is the run log (#1954): each row is read through
        ``Control.run_log_records`` and rebuilt by ``RunLogRecord``. Available at
        any point in the log's life, independently of ``close``.

        Returns
        -------
        list[dict[str, Any]]
            The records in written order; ``[]`` when the log has no Control.
        """
        if self.control is None:
            return []
        return [RunLogRecord(row).record()
                for row in self.control.run_log_records(self.run_id)]

    def summary(self) -> Optional[dict[str, Any]]:
        """Build this log's results summary from its records, without persisting it.

        Returns
        -------
        dict[str, Any] | None
            The summary; None when the log has no records to summarize.
        """
        from datetime import datetime, timezone

        records = self.records()
        if not records:
            return None
        related = self._record_index(records)
        sections = self._run_log_sections(records, related=related)
        identity = self._run_log_identity(records, sections)
        return results_summary.build_results_summary(
            sections, identity, records, {"kind": "app"},
            timestamp=datetime.now(timezone.utc).isoformat(),
            normalized_artifacts=self.normalize_artifacts(records, related=related),
        )

    def generate_summary(self) -> Optional[int]:
        """Build this log's results summary and persist it as a RESULTS_SUMMARY record.

        Returns
        -------
        int | None
            What ``append`` returns for the persisted record; None when there is
            no summary to persist.
        """
        summary = self.summary()
        if summary is None:
            return None
        fields = dict(summary)
        fields.pop("record_type", None)
        return self.append("RESULTS_SUMMARY", payload_fields=fields)

    def interpret_records(self, application_ai: Any, runtime: Any) -> Any:
        """Interpret this log's records through the governed interpretation task.

        Parameters
        ----------
        application_ai : Any
            The caller's ``ApplicationAI``, which runs the task.
        runtime : Any
            The caller's runtime, passed to ``run_to_end`` and not held here.

        Returns
        -------
        Any
            What ``application_ai.run_to_end`` returns.
        """
        from rey_lib.ai.evidence import INTERPRETATION_TASK

        records = self.records()
        return application_ai.run_to_end(
            runtime, INTERPRETATION_TASK, json.dumps(records, default=str, indent=2),
            origin=self.parent_context(),
        )

    def interpret_summary(self, application_ai: Any, runtime: Any) -> Any:
        """Interpret this log's results summary through the governed interpretation task.

        Parameters
        ----------
        application_ai : Any
            The caller's ``ApplicationAI``, which runs the task.
        runtime : Any
            The caller's runtime, passed to ``run_to_end`` and not held here.

        Returns
        -------
        Any
            What ``application_ai.run_to_end`` returns; None when the log has no
            summary to interpret.
        """
        from rey_lib.ai.evidence import INTERPRETATION_TASK

        summary = self.summary()
        if summary is None:
            return None
        return application_ai.run_to_end(
            runtime, INTERPRETATION_TASK, json.dumps(summary, default=str, indent=2),
            context={"record_type": summary["record_type"], "record": summary},
            origin=self.parent_context(),
        )

    def close(self) -> None:
        """Complete this log's automatic summary and timeline, once.

        The runtime calls this after the run ends and before its persistence
        dependencies are collected. Child runs sharing this log do not close it.
        A log without terminal evidence or a JSONL output is not summarized.
        Summary/diagnostic failures never replace the execution's outcome.
        """
        if self._closed:
            return
        from rey_lib.errors.error_utils import AppError

        try:
            if self.phases.active_phase() is not None:
                self.enter_phase("summarize")
            types = [RunLogRecord(record).record_type for record in self.records()]
            if "RUN_COMPLETE" in types and "RESULTS_SUMMARY" not in types:
                self.generate_summary()
        except Exception as exc:  # noqa: BLE001 -- this is the log's completion boundary
            error = exc if isinstance(exc, AppError) else AppError(
                f"unexpected {type(exc).__name__}")
            if error is not exc:
                error.__cause__ = exc
            error.report(f"summarizing run {self.run_id}", source=__name__)
        finally:
            try:
                # Summary work is inside the partition; persisting RUN_PHASES
                # follows its final mark and is outside it, as before.
                if self.phases.finish():
                    self.append(
                        "RUN_PHASES", phases=self.phases.phases(),
                        total_ms=self.phases.total_ms(),
                        unattributed_ms=self.phases.unattributed_ms(),
                    )
            except Exception as exc:  # noqa: BLE001 -- diagnostics never replace execution
                error = exc if isinstance(exc, AppError) else AppError(
                    f"unexpected {type(exc).__name__}")
                if error is not exc:
                    error.__cause__ = exc
                error.report(f"recording phases for run {self.run_id}", source=__name__)
            self._closed = True

    @property
    def is_closed(self) -> bool:
        """Whether this run log has been collected."""
        return self._closed

    # -- writing -------------------------------------------------------------

    def append(self, record_type: str, *, message: str = "", run: Any = None,
               payload_fields: Mapping[str, Any] | None = None,
               **fields: Any) -> int | None:
        """Build one typed record and hand it to the logging writer.

        Returns the ``control.run_log`` id the database minted -- the one API
        for "what run-log record did I just write", which a governed record may
        point at -- or None when the database is not a selected output.

        ``run`` is the step Run the record belongs to (#1989). Its identity,
        logging position and batch step are the record's, given by the Run and
        not read from shared state; the Run's position is the Run's to move. None
        writes a process-level record at this log's own position.

        ``payload_fields`` carries a record's document fields apart from this
        method's own keywords, so a document field named ``run`` stays the
        document's and is not taken for the step Run. Keyword ``fields`` take
        precedence on a duplicate; the mapping itself is not modified.

        Never raises: logging must not mask application execution. A record
        that could not be committed to every selected output returns ``None``.
        """
        from rey_lib.logs.record_validation import _validate_run_record_fields

        if payload_fields is not None:
            fields = {**payload_fields, **fields}
        _validate_run_record_fields(record_type, fields)
        try:
            context = self.run_fields(run)
            if run is not None:
                fields = {"step_id": run.subject_id, "step_name": run.subject_name,
                          "step_sequence": run.step_sequence, **fields}
            record = self._builder.run_record(record_type, message, fields, run=context)
            if run is None:
                run_log_id = self.writer.write(record)
                self.recorded(context["nest_level"], run_log_id)
            else:
                run_log_id = self.writer.write(record, batch_step_id=run.batch_step_id)
            return run_log_id
        except Exception as exc:  # noqa: BLE001 — logging must never mask execution.
            from rey_lib.logs.app_logger import AppLogger

            AppLogger(__name__).warning(
                "run log: could not append %s record: %s", record_type, exc
            )
            return None

    def parent_context(self) -> dict[str, Any]:
        """This run's current place, for evidence another process records under it.

        What ``append`` would stamp a record with right now (#1305): the run, the
        record a new record is parented to at the current nesting, that nesting,
        the ambient correlation, and the application. Handed to a call that another
        process executes -- an AI task through ApplicationAI -- so the evidence it
        records is this run's, under this record, and never the executing
        process's own.
        """
        from rey_lib.logs.record_enrichment import current_correlation

        fields = self.run_fields()
        correlation = current_correlation() or {}
        return {
            "run_id": fields["run_id"],
            "parent_run_log_id": fields["parent_run_log_id"],
            "nest_level": fields["nest_level"],
            "correlation_id": str(correlation.get("correlation_id") or ""),
            "app": self.app or "",
        }

    def append_under(self, parent: Any, record_type: str, *, message: str = "",
                     **fields: Any) -> int | None:
        """Build one typed record under an explicitly supplied parent and write it.

        ``parent`` is another execution's place, as its owner stated it
        (``parent_context``): ``run_id`` and ``parent_run_log_id``, both required;
        ``nest_level``, ``correlation_id`` and ``app`` as it had them. The record
        is THAT run's -- its identity, parent and nesting come from ``parent`` and
        from nothing of this run -- and goes to the database output only
        (``LogWriter.write_database``), the one output shared across processes
        (#1305).

        A write that fails is reported once and answers None, as ``append`` does:
        logging must not mask execution. A parent that is not one is refused
        instead: evidence is never attached to a substituted run.

        Raises:
            ConfigError: When ``parent`` lacks an integer ``run_id`` or
                ``parent_run_log_id``.
        """
        from rey_lib.errors.error_utils import AppError, ConfigError
        from rey_lib.logs.record_validation import _validate_run_record_fields

        try:
            run_id = int(parent["run_id"])
            parent_run_log_id = int(parent["parent_run_log_id"])
        except (KeyError, TypeError, ValueError) as missing:
            raise ConfigError(
                "A record written under a supplied parent needs that parent's run_id "
                f"and parent_run_log_id; got {parent!r}."
            ) from missing
        _validate_run_record_fields(record_type, fields)
        run: dict[str, Any] = {
            "run_id": run_id, "run_timestamp": "", "lineage": {},
            "nest_level": int(parent.get("nest_level") or 0),
            "parent_run_log_id": parent_run_log_id,
        }
        if parent.get("app"):
            run["app"] = str(parent["app"])
        if parent.get("correlation_id"):
            fields = {**fields, "correlation_id": str(parent["correlation_id"])}
        try:
            record = self._builder.run_record(record_type, message, fields, run=run)
            return self.writer.write_database(record)
        except AppError as refused:
            refused.report(f"run log: could not record {record_type} under run {run_id}",
                           source=__name__)
            return None
        except Exception as exc:  # noqa: BLE001 — logging must never mask execution.
            from rey_lib.logs.app_logger import AppLogger

            AppLogger(__name__).warning(
                "run log: could not append %s under run %s: %s", record_type, run_id, exc
            )
            return None

    # -- structural records and steps ----------------------------------------


    def open_batch(self, batch_name: str) -> None:
        """No longer starts a batch. Kept so existing callers do not break.

        THE BATCH BELONGS TO THE CONTROL LIFECYCLE. It is started where the
        run-starting Control is created, because every governed routine opens
        a step beneath a parent and needs one to exist before it runs. Deciding
        that here made the batch depend on ``run_store``, which answers a
        different question -- where run-log RECORDS go -- and left four of six
        installations doing database work with no batch at all.

        ``new_batch`` reuse is honoured in the same place now: a Control that
        arrives with a ``batch_id`` already bound continues that batch.
        """
        del batch_name

    def close_batch(self, status: str, message: str = "") -> None:
        """No longer ends the batch. Kept so existing callers do not break.

        Ending it belongs with starting it, in the Control lifecycle, after the
        steps beneath it are closed.
        """
        del status, message

    def open_step(self, step_name: str, step_sequence: int,
                  step_type: str = "") -> Optional[int]:
        """Forward the step-start event to Control; the batch step id it opened.

        Not gated on the destination. A step is opened because there is a
        Control to open it on, not because this log writes its records to the
        database -- those are different questions, and conflating them is what
        left work unattributed.

        The id is returned to the step's Run, which owns it and names it again
        when the step closes (#1989). None when there is no Control.
        """
        if self.control is None:
            return None
        return self.control.start_step(
            step_name=step_name, step_sequence=step_sequence,
            step_type=step_type or None, required=True,
        )

    def close_step(self, status: str, message: str = "", *,
                   batch_step_id: Optional[int]) -> None:
        """Forward the step-end event for ``batch_step_id`` to Control.

        Gated on having a Control, not on the destination, for the same reason
        as :meth:`open_step`. ``batch_step_id`` is the id :meth:`open_step`
        returned to the step's Run (#1989); a step that was never opened has
        nothing to close.
        """
        if self.control is None or batch_step_id is None:
            return
        control = self.control
        control.end_step(status=status, message=message or None, required=True,
                         batch_step_id=batch_step_id)
        # REALIGN TO THE ROOT, do not blank it. batch_root_step_id is the
        # permanent anchor for the life of the batch; between steps, work still
        # has somewhere to hang. Nulling it left governed routines called
        # outside a step with no parent at all, and f_batch_step_begin refuses
        # when it is given neither a batch nor a parent.
        control.batch_step_id = control.batch_root_step_id

    def _redact_secret_metadata(self, value: Any) -> Any:
        """Return metadata with secret-like values masked (recurses dicts/lists)."""
        if isinstance(value, dict):
            return {
                key: ("***redacted***" if _SECRET_KEY_RE.search(str(key))
                      else self._redact_secret_metadata(val))
                for key, val in value.items()
            }
        if isinstance(value, list):
            return [self._redact_secret_metadata(item) for item in value]
        return value

    def _artifact_lineage(self, records: list[dict[str, Any]]) -> dict[str, str]:
        """Return a source_path -> target_path map from FILE_OPERATION move events."""
        moves: dict[str, str] = {}
        for record in records:
            if str(record.get("record_type") or "").upper() != "FILE_OPERATION":
                continue
            if str(record.get("operation") or "").lower() not in _MOVE_OPERATIONS:
                continue
            source = str(record.get("source_path") or "")
            target = str(record.get("target_path") or record.get("destination_path")
                         or record.get("current_path") or "")
            if source and target:
                moves[source] = target
        return moves

    def _resolve_current_path(self, path: str, moves: dict[str, str]) -> str:
        """Follow the movement chain from ``path`` to its final known location."""
        current = path
        seen: set[str] = set()
        while current in moves and current not in seen:
            seen.add(current)
            current = moves[current]
        return current

    def _record_index(self, records: list[dict[str, Any]]) -> tuple[dict, dict]:
        """Return the relation from value to records, built once per summary.

        The first map gives each grounding value the 1-based source lines of the
        records that hold it; the second gives each such line its record id.
        """
        lines_by_value: dict[str, list[int]] = {}
        ids_by_line: dict[int, str] = {}
        for index, record in enumerate(records, start=1):
            values = {str(record.get(key) or "") for key in (
                "path", "source_path", "target_path", "destination_path",
                "current_path", "artifact_id", "correlation_id")}
            values.discard("")
            for value in values:
                lines_by_value.setdefault(value, []).append(index)
            record_id = (record.get("run_log_id") or record.get("artifact_id")
                         or record.get("correlation_id"))
            if record_id:
                ids_by_line[index] = str(record_id)
        return lines_by_value, ids_by_line

    def _related_records(
        self, related: tuple[dict, dict], keys: set[str]
    ) -> tuple[list[str], list[int]]:
        """Return (record ids, 1-based source lines) of records grounded to ``keys``."""
        lines_by_value, ids_by_line = related
        lines = sorted({line for key in keys for line in lines_by_value.get(key, ())})
        return [ids_by_line[line] for line in lines if line in ids_by_line], lines

    def _producer_for(self, record: dict[str, Any]) -> str:
        """Return the artifact's producer from its explicit tag, else its app, else unknown."""
        producer = str(record.get("producer") or "").strip()
        if producer:
            return producer
        return _APP_TO_PRODUCER.get(str(record.get("app") or "").strip(), "unknown")

    def _artifact_source_records(self, records: list[dict[str, Any]]):
        """Yield the records that create artifacts (references + manifest entries)."""
        for record in records:
            record_type = str(record.get("record_type") or "").upper()
            if record_type == "ARTIFACT_REFERENCE":
                event = str(record.get("event") or "").lower()
                if event and event not in _ARTIFACT_CREATE_EVENTS:
                    continue
                yield record
            elif record_type in ("ARTIFACT_MANIFEST", "RELEVANT_FILE_MANIFEST"):
                for entry in self._manifest_files(record):
                    yield {**entry, "record_type": "ARTIFACT_MANIFEST",
                           "producer": record.get("producer"), "app": record.get("app")}

    def _merge_artifact(self, into: dict[str, Any], other: dict[str, Any]) -> None:
        """Merge a duplicate artifact for the same file into an existing entry."""
        for field in (
            "source_path", "artifact_type", "producer", "producing_step", "metadata", "id",
            "exists", "size_bytes", "modified_at", "hash", "sha256",
        ):
            if not into.get(field) and other.get(field):
                into[field] = other[field]
        if other.get("safe_to_preview") is False:
            into["safe_to_preview"] = False
        # Sensitivity narrows the other way: a record combined with a sensitive one
        # is sensitive. Classification can only ever become more restrictive, so a
        # merge cannot lose the fact that something in here must be protected.
        if other.get(SENSITIVE_FIELD) is True:
            into[SENSITIVE_FIELD] = True
        for field in ("related_log_record_ids", "related_source_lines"):
            merged = list(dict.fromkeys(into[field] + other[field]))
            into[field] = merged

    def _apply_redacted_preference(self, artifacts: list[dict[str, Any]]) -> None:
        """Prefer redacted outputs over the originals they were produced from."""
        by_path: dict[str, dict[str, Any]] = {}
        for artifact in artifacts:
            by_path.setdefault(artifact["path"], artifact)
            by_path.setdefault(artifact["current_path"], artifact)
        for artifact in artifacts:
            is_redacted = (artifact.get("artifact_type") == "redacted_file"
                           or artifact.get("producer") == "redactor")
            source = artifact.get("source_path") or ""
            if not is_redacted or not source:
                continue
            original = by_path.get(source)
            if original is not None and original is not artifact:
                original["preferred"] = False
                original["redacted_by"] = artifact["path"]

    def normalize_artifacts(
        self,
        records: list[dict[str, Any]],
        *,
        related: tuple[dict, dict] | None = None,
    ) -> list[dict[str, Any]]:
        """Normalize run-log records into grounded, producer-tagged artifacts.

        Reads artifact-creating records (ARTIFACT_REFERENCE / manifest entries) and
        FILE_OPERATION movement events; returns one entry per artifact with its
        producer, type, movement-resolved ``current_path``, related log record
        ids/source lines, and secret-redacted metadata. Duplicate evidence for the
        same file is merged, and redacted outputs are preferred over their originals.
        The input is this log's completion-local parsed evidence; no files
        are read and no alternate record store is retained.

        Parameters
        ----------
        records : list[dict[str, Any]]
            Parsed, ordered run-log records.
        related : tuple[dict, dict] | None
            The record index of ``records``; built here when not handed over.

        Returns
        -------
        list[dict[str, Any]]
            Normalized artifact entries, in first-seen order.
        """
        if related is None:
            related = self._record_index(records)
        records = list(records or [])
        moves = self._artifact_lineage(records)
        by_key: dict[str, dict[str, Any]] = {}
        order: list[str] = []

        for record in self._artifact_source_records(records):
            path = str(record.get("path") or "")
            if not path:
                continue
            current = self._resolve_current_path(path, moves)
            keys = {path, current}
            for field in ("source_path", "artifact_id", "correlation_id"):
                value = str(record.get(field) or "")
                if value:
                    keys.add(value)
            ids, lines = self._related_records(related, keys)
            artifact = {
                "id": str(record.get("artifact_id") or path),
                "label": str(record.get("display_name") or record.get("name")
                             or Path(path).name),
                "producer": self._producer_for(record),
                # Producing step is typed evidence: ARTIFACT_REFERENCE records carry
                # created_by_step (step_name as a fallback where present). It is recovered
                # from the record here — never inferred from filenames, paths, or grouping.
                "producing_step": str(record.get("created_by_step")
                                      or record.get("step_name") or ""),
                "artifact_type": str(record.get("artifact_type")
                                     or record.get("artifact_role")
                                     or record.get("file_role") or ""),
                "path": path,
                "source_path": str(record.get("source_path") or ""),
                "current_path": current,
                "viewer_type": str(record.get("viewer_type") or "file"),
                "safe_to_preview": bool(record.get("safe_to_preview", True)),
                "preferred": True,
                "related_log_record_ids": ids,
                "related_source_lines": lines,
                "metadata": self._redact_secret_metadata(record.get("metadata") or {}),
            }
            for field in ("exists", "size_bytes", "modified_at", "hash", "sha256"):
                if field in record:
                    artifact[field] = record[field]
            key = current or path
            if key in by_key:
                self._merge_artifact(by_key[key], artifact)
            else:
                by_key[key] = artifact
                order.append(key)

        artifacts = [by_key[key] for key in order]
        self._apply_redacted_preference(artifacts)
        return artifacts

    def _empty_run_sections(self) -> dict[str, Any]:
        """Return the empty three-group projection (SGC_Rey_Log_Writer_Run_View_Groups)."""
        return {
            "execution": {"records": [], "count": 0},
            "files": {
                "input_files": {"records": [], "files": [], "count": 0},
                "config_files": {"records": [], "files": [], "count": 0},
                "file_operations": {"records": [], "files": [], "count": 0},
                "artifacts": {"records": [], "files": [], "count": 0},
                "count": 0,
            },
            "results": {"records": [], "count": 0},
        }

    def _run_log_sections(
        self,
        records: list[dict[str, Any]],
        *,
        related: tuple[dict, dict] | None = None,
    ) -> dict[str, Any]:
        """Project typed run-log records into execution/files/results groups.

        File movement (FILE_OPERATION) stays in execution and is additionally surfaced
        as a file-centric ``files.file_operations`` view. Only created/generated files
        become artifacts; moved/copied/read files never do.
        """
        if related is None:
            related = self._record_index(records)
        sections = self._empty_run_sections()
        files = sections["files"]
        # One canonical movement map for the whole run, reused for file-operation lineage
        # (never a second lineage algorithm).
        moves = self._artifact_lineage(records)
        for record in records:
            record_type = str(record.get("record_type") or record.get("event_type") or "").upper()
            record_group = str(record.get("record_group") or "").lower()

            if record_type in _RUN_EXECUTION_TYPES or record_group == "execution":
                sections["execution"]["records"].append(record)

            if record_type in _RUN_RESULT_TYPES or record_group in ("results", "run_result"):
                sections["results"]["records"].append(record)

            if record_type == "INPUT_FILE_REFERENCE":
                files["input_files"]["records"].append(record)
                entry = self._file_entry_from_record(record, "input")
                if entry:
                    files["input_files"]["files"].append(entry)
            elif record_type in ("CONFIG_FILE_MANIFEST", "RELEVANT_FILE_MANIFEST"):
                files["config_files"]["records"].append(record)
                files["config_files"]["files"].extend(self._manifest_files(record))
            elif record_type in ("CONFIG_FILE_REFERENCE", "RELEVANT_FILE"):
                files["config_files"]["records"].append(record)
                entry = self._file_entry_from_record(record, "config")
                if entry:
                    files["config_files"]["files"].append(entry)
            elif record_type == "FILE_OPERATION":
                files["file_operations"]["records"].append(record)
                files["file_operations"]["files"].append(
                    self._file_operation_entry(record, related, moves)
                )
            elif record_type == "ARTIFACT_MANIFEST":
                files["artifacts"]["records"].append(record)
                files["artifacts"]["files"].extend(self._manifest_files(record))
            elif record_type == "ARTIFACT_REFERENCE":
                event = str(record.get("event") or "").lower()
                if event in _ARTIFACT_IGNORE_EVENTS:
                    continue
                if event and event not in _ARTIFACT_CREATE_EVENTS:
                    continue
                files["artifacts"]["records"].append(record)
                entry = self._file_entry_from_record(record, "artifact")
                if entry:
                    files["artifacts"]["files"].append(entry)

        sections["execution"]["count"] = len(sections["execution"]["records"])
        sections["results"]["count"] = len(sections["results"]["records"])
        total_files = 0
        for key in ("input_files", "config_files", "artifacts"):
            subgroup = files[key]
            subgroup["files"] = self._dedupe_file_entries(subgroup["files"])
            subgroup["count"] = len(subgroup["files"])
            total_files += subgroup["count"]
        # File operations are deduped by stable evidence identity (repeated evidence for
        # the same operation collapses; genuinely distinct operations are preserved).
        files["file_operations"]["files"] = self._dedupe_file_operations(
            files["file_operations"]["files"]
        )
        files["file_operations"]["count"] = len(files["file_operations"]["files"])
        total_files += len(files["file_operations"]["files"])
        files["count"] = total_files
        return sections

    def _file_operation_id(self, record: dict[str, Any]) -> str:
        """Return a deterministic, stable id for a projected file operation.

        Derived from the operation's own typed evidence — run identity, step, operation
        type, and the RAW source/target/destination paths (never the lineage-resolved
        current path, so distinct moves in a chain stay distinct). The same source
        evidence always yields the same id; genuinely distinct operations differ. Never
        uses object identity, randomness, filenames, or position.
        """
        parts = [
            str(record.get("run_id") or ""),
            str(record.get("run_timestamp") or ""),
            str(record.get("step_name") or record.get("step_id") or ""),
            str(record.get("step_sequence") or ""),
            str(record.get("operation") or ""),
            str(record.get("source_path") or ""),
            str(record.get("target_path") or ""),
            str(record.get("destination_path") or ""),
        ]
        digest = hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:12]
        ts = str(record.get("run_timestamp") or "")
        step = str(record.get("step_name") or record.get("step_id") or "step")
        seq = str(record.get("step_sequence") or "0")
        return f"fileop-{ts}-{step}-{seq}-{digest}"


    def _file_operation_entry(self,
        record: dict[str, Any],
        related: tuple,
        moves: dict[str, str],
    ) -> dict[str, Any]:
        """Return an enriched, file-centric row for a FILE_OPERATION execution record.

        Adds, from typed evidence only (SGC_Rey_Lib_File_Operation_Evidence_Backend_Projection):
        a stable operation id, the lineage-resolved current path across chained moves,
        related log record ids / source lines, viewer/open/copy capability flags (with
        capability-gated actions), and execution ownership metadata. Missing optional
        fields render as empty/None — never fabricated from filenames or paths.
        """
        source_path = str(record.get("source_path") or "")
        target_path = str(record.get("target_path") or "")
        destination_path = str(record.get("destination_path") or "")
        raw_path = target_path or source_path or str(record.get("path") or "")
        # Best current path: start from where this operation put the file (current ->
        # destination -> target -> source) then follow the movement chain to its end.
        endpoint = (str(record.get("current_path") or "") or destination_path
                    or target_path or source_path)
        current_path = self._resolve_current_path(endpoint, moves) if endpoint else ""

        keys = {source_path, target_path, destination_path, raw_path, endpoint, current_path}
        # Also ground related records by this operation's own correlation/artifact ids,
        # so correlated non-path records (e.g. STEP_END) are linked as evidence.
        for field in ("correlation_id", "artifact_id"):
            keys.add(str(record.get(field) or ""))
        keys.discard("")
        related_ids, related_lines = self._related_records(related, keys)

        display_source = current_path or raw_path
        return {
            "id": self._file_operation_id(record),
            "path": raw_path,
            "display_name": Path(display_source).name if display_source else "",
            "operation": str(record.get("operation") or ""),
            "source_path": source_path,
            "target_path": target_path,
            "destination_path": destination_path,
            "current_path": current_path,
            "status": str(record.get("status") or ""),
            "viewer_type": str(record.get("viewer_type") or "file"),
            "producing_app": str(record.get("producer") or record.get("app") or ""),
            "pipeline_name": str(record.get("pipeline_name") or ""),
            "run_id": str(record.get("run_id") or ""),
            "run_timestamp": str(record.get("run_timestamp") or ""),
            "step_id": str(record.get("step_id") or ""),
            "step_name": str(record.get("step_name") or ""),
            "step_sequence": record.get("step_sequence"),
            "related_log_record_ids": related_ids,
            "related_source_lines": related_lines,
            "exists": record.get("exists"),
            "size_bytes": record.get("size_bytes"),
            "modified_at": str(record.get("modified_at") or ""),
        }

    def _dedupe_file_operations(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Collapse repeated evidence for the same operation by stable id, keeping order.

        Deduplicates on the deterministic operation id (stable evidence identity), so
        duplicate rows for the same operation collapse while genuinely distinct
        operations — different type or source/target — are preserved.
        """
        seen: set[str] = set()
        deduped: list[dict[str, Any]] = []
        for entry in entries:
            entry_id = str(entry.get("id") or "")
            if entry_id in seen:
                continue
            seen.add(entry_id)
            deduped.append(entry)
        return deduped

    def _manifest_files(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        raw = record.get("files") or record.get("artifacts") or []
        files = raw.values() if isinstance(raw, dict) else raw
        result: list[dict[str, Any]] = []
        for item in files:
            if isinstance(item, str):
                result.append({"path": item, "display_name": Path(item).name})
            elif isinstance(item, dict):
                path = str(item.get("path") or item.get("artifact_path") or "")
                if not path:
                    continue
                entry = {
                    "path": path,
                    "display_name": str(item.get("display_name") or item.get("name") or Path(path).name),
                    "file_role": str(item.get("file_role") or item.get("role") or ""),
                    "status": str(item.get("status") or ""),
                }
                for key in (
                    "config_name", "config_type", "source", "exists", "hash",
                    "config_hash", "safe_to_preview", "size_bytes", "modified_at",
                    "sha256", "artifact_group", "producing_app", "producing_step",
                    "preferred_viewer", "viewer_type", "source_path", "operation",
                    "mime_type", "extension", "checksum", "lineage_resolved",
                    "temporary", "retention", "metadata",
                ):
                    if key in item:
                        entry[key] = item[key]
                result.append(entry)
        return result

    def _file_entry_from_record(self, record: dict[str, Any], default_role: str) -> dict[str, Any] | None:
        path = str(record.get("path") or record.get("file_path") or record.get("artifact_path") or "")
        if not path:
            return None
        entry = {
            "path": path,
            "display_name": str(record.get("display_name") or record.get("name") or Path(path).name),
            "file_role": str(record.get("file_role") or record.get("role")
                             or record.get("artifact_role") or default_role),
            "step_name": str(record.get("step_name") or ""),
            "status": str(record.get("status") or ""),
        }
        for key in (
            "config_name", "config_type", "source", "exists", "hash",
            "config_hash", "safe_to_preview", "size_bytes", "modified_at",
            "sha256",
        ):
            if key in record:
                entry[key] = record[key]
        return entry

    def _dedupe_file_entries(self, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows: dict[str, dict[str, Any]] = {}
        for file in files:
            path = str(file.get("path") or "")
            if path:
                rows[path] = file
        return sorted(rows.values(), key=lambda row: str(row.get("display_name") or row.get("path") or "").lower())

    def _run_log_identity(self, records: list[dict[str, Any]], sections: dict[str, Any]) -> dict[str, Any]:
        """Return the identity of the **top-level execution** this log is the artifact of.

        One run log is one top-level execution artifact, not one run. A pipeline and
        every step it spawns share a log: the child inherits ``run_log_path`` and
        mints its own ``run_id``, so several runs appear in one file, linked by
        ``parent_run_id``.

        So ``run_id`` here is the top-level run -- the one the parent opened the log
        with, taken from the first record -- and never "the only run in this file".
        This completion operation describes one artifact and must not be
        overloaded to reconstruct a run tree.

        ``warning_count`` and ``error_count`` are **tree-wide aggregates**: every
        warning and error written to this log, by the top-level run and by every
        child beneath it. That is the count for the execution as a whole, which is
        what a reader of a run artifact is asking for, and it is not the top-level
        run's own count.
        """
        if not records:
            raise RunLogIdentityError(f"Run log holds no records: run {self.run_id}")
        first = records[0]
        # Kept as the record holds it -- the identity is the manifest's integer key
        # and the projection reports it, so a string copy here would be a second
        # representation reaching every reader of a run artifact. Matching below
        # still compares as text, which costs nothing and tolerates either.
        top_level_run_id = first.get("run_id")
        if top_level_run_id in (None, ""):
            raise RunLogIdentityError(
                f"Run log's first record carries no run_id: run {self.run_id}. Every durable run "
                "record carries one; a record without it is malformed, not legacy."
            )
        # The latest lifecycle record of the top-level run, matched by id rather
        # than taken as the last one written. Children write their own, and relying
        # on the parent finishing last made the reported status depend on completion
        # ordering rather than on identity.
        lifecycle = next(
            (
                record for record in reversed(records)
                if str(record.get("record_type") or "").upper() in ("RUN_START", "RUN_COMPLETE")
                and str(record.get("run_id") or "") == str(top_level_run_id)
            ),
            {},
        )
        # A RUN_START no RUN_COMPLETE answers is an unfinished direction (#3187):
        # it failed and has no end, whatever an earlier direction completed with.
        unfinished = str(lifecycle.get("record_type") or "").upper() == "RUN_START"
        complete = {} if unfinished else lifecycle
        warning_count = sum(
            1 for record in records
            if str(record.get("record_type") or "").upper() == "WARNING"
        )
        error_count = sum(
            1 for record in records
            if str(record.get("record_type") or "").upper() == "ERROR"
        )
        return {
            # The top-level run this artifact belongs to. See the docstring above.
            "run_id": top_level_run_id,
            "run_timestamp": str(first.get("run_timestamp") or self.run_timestamp),
            "run_started_at": str(first.get("run_started_at") or first.get("timestamp") or ""),
            "run_completed_at": str(complete.get("timestamp") or ""),
            "status": "failed" if unfinished else str(complete.get("status") or ""),
            "warning_count": warning_count,
            "error_count": error_count,
            "app": str(first.get("app") or ""),
            "workflow": str(first.get("workflow") or first.get("workflow_name") or ""),
            "pipeline": str(first.get("pipeline") or first.get("pipeline_name") or ""),
            "execution_count": sections["execution"]["count"],
            "input_file_count": sections["files"]["input_files"]["count"],
            "config_file_count": sections["files"]["config_files"]["count"],
            "file_operation_count": sections["files"]["file_operations"]["count"],
            "artifact_count": sections["files"]["artifacts"]["count"],
            "file_count": sections["files"]["count"],
            "result_count": sections["results"]["count"],
        }

