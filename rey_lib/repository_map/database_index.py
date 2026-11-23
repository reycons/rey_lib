"""The relational destination for a database index.

Sibling of :mod:`code_index_database`, and the same contract: fill the schema's
staging tables, call the schema's promotion procedure, hold no privilege on
storage. ``code.p_publish_database`` validates, empties storage, repopulates it
from staging and empties staging inside one call, so a failure anywhere leaves
the previous index exactly as it was.

**One source row for the database, never one per schema.** The source is the
database the connection reaches; the schema is a column on the object. An index
holding one schema is an incomplete publication of one source, not several
sources.

**Metadata only.** What arrives here came from the catalog and from routine
definitions. No row of any indexed table is read, and nothing here would know
what to do with one.
"""

from __future__ import annotations

from typing import Any

from rey_lib.db.database_objects import DatabaseObjectIdentity, DatabaseTable
from rey_lib.db.db_adapter import DBAdapter
from rey_lib.db.procedure_map import ProcedureMap, get_procedure_map
from rey_lib.logs.app_logger import AppLogger
from rey_lib.repository_map.code_index_database import require_parent_batch_step

__all__ = ["DatabaseIndexWriter"]

logger = AppLogger(__name__)

SCHEMA = "code"

#: The procedure map the promotion is bound in, and its binding (#541).
_MAP = "code"
_PUBLISH = "publish_database_index"

#: Where the database index is staged before it is published (backlog 855).
STAGE_SCHEMA = "code_stage"

_SOURCE_COLUMNS = ("source_key", "provider", "catalog_name", "generator_version")
_OBJECT_COLUMNS = (
    "source_key", "schema_name", "object_name", "object_type", "signature",
    "provider_object_id", "definition_hash", "reference_analysis_status",
    # The text, not only its hash. A reader opening the object needs what it
    # says; the hash only says whether it changed.
    "definition",
    # The return SHAPE of a routine. `signature` is its arguments and says
    # nothing about what it gives back, so without these two a caller cannot
    # tell a routine that yields rows from one that yields a value.
    "returns_set", "return_type_kind",
)
_MEMBER_COLUMNS = (
    "source_key", "schema_name", "object_name", "object_type", "signature",
    "member_kind", "member_name", "ordinal", "data_type", "member_mode",
    "provider_member_id",
    # Whether a caller may omit this argument. Always false for a column.
    "has_default",
    # A transform's expression (#1425), a statement's text (#1469); empty otherwise.
    "expression",
    # A statement's line in its routine's definition (#1469); NULL where unknown.
    "source_line",
    # What that expression is written in, as its provider read it (#1577); NULL
    # where there is no expression.
    "language",
)
_OBSERVATION_COLUMNS = (
    "from_source_key", "from_schema_name", "from_object_name",
    "from_object_type", "from_signature", "from_member_kind",
    "from_member_name", "from_ordinal",
    "to_source_key", "to_schema_name", "to_object_name", "to_object_type",
    "to_signature", "to_member_kind", "to_member_name", "to_ordinal",
    "reference_kind", "observed_target", "resolution",
    "observed_definition_hash", "statement_ordinal", "source_line",
    "source_column", "fact_source", "evidence",
    # What the observation does to its target (#1469); empty where not an operation.
    "operation",
)

#: Emptied before filling, so a previous run that staged and failed to promote
#: cannot be published as part of the next one.
_STAGING = (
    "db_observation_stage",
    "db_member_stage",
    "db_object_stage",
    "db_source_stage",
)


class DatabaseIndexWriter:
    """Stages one database's catalog facts and promotes them in one call."""

    def __init__(self, adapter: DBAdapter, connection: Any, ctx: Any,
                 run_log: Any = None) -> None:
        """Hold the adapter and the connection the index is published through.

        Args:
            adapter: The database adapter.
            connection: An open connection handle.
            ctx: The run's context, holding the ``code`` procedure map (#541).
            run_log: The run's evidence recorder, which the promotion is logged to.
        """
        self._adapter = adapter
        self._connection = connection
        self._ctx = ctx
        self._run_log = run_log

    def replace_index(
        self,
        *,
        source_key: str,
        provider: str,
        catalog_name: str,
        generator_version: str,
        objects: list[dict[str, Any]],
        members: list[dict[str, Any]],
        observations: list[dict[str, Any]],
        parent_batch_step_id: Any,
    ) -> None:
        """Replace the published database index with this inspection.

        Args:
            source_key: Identity of the database, not of a schema.
            provider: The provider the facts came from.
            catalog_name: The catalog the connection reaches.
            generator_version: What produced this inspection.
            objects: Normalized objects, without their source key.
            members: Normalized members, without their source key.
            observations: Reference observations, without their source keys.
            parent_batch_step_id: The run's batch step. **Required** (#270):
                ``code.p_publish_database`` records its own step beneath it.

        Raises:
            StateError: No parent step was supplied; nothing is staged.
            DatabaseError: If staging or promotion fails. The published index is
                untouched in that case, which is the schema's guarantee and not
                this writer's.
        """
        require_parent_batch_step(parent_batch_step_id, "publishing the database index")
        self._clear_staging()

        self._stage("db_source_stage", [{
            "source_key": source_key,
            "provider": provider,
            "catalog_name": catalog_name,
            "generator_version": generator_version,
        }], _SOURCE_COLUMNS)

        self._stage(
            "db_object_stage",
            [{**row, "source_key": source_key} for row in objects],
            _OBJECT_COLUMNS,
        )
        self._stage(
            "db_member_stage",
            [{"expression": None, "source_line": None, "language": None, **row,
              "source_key": source_key}
             for row in members],
            _MEMBER_COLUMNS,
        )
        # The origin always carries the source key. The TARGET carries it only
        # where the observation resolved: the schema's own contract is
        # (resolution = 'exact') <> (to_source_key <> ''), so a target source
        # on an unresolved observation claims a binding that was never made,
        # and the publication refuses it -- correctly.
        self._stage(
            "db_observation_stage",
            [
                {
                    "operation": "",
                    **row,
                    "from_source_key": source_key,
                    "to_source_key": (
                        source_key if str(row.get("resolution")) == "exact" else ""
                    ),
                }
                for row in observations
            ],
            _OBSERVATION_COLUMNS,
        )

        logger.debug(
            "Staged %d objects, %d members, %d observations for %s",
            len(objects), len(members), len(observations), source_key,
        )
        self._call(_PUBLISH, parent_batch_step_id)

    def _clear_staging(self) -> None:
        """Empty every staging table, deepest dependency first."""
        for table in _STAGING:
            DatabaseTable.delete_all_rows(
                self._connection,
                DatabaseObjectIdentity(connection="", catalog="", schema=STAGE_SCHEMA, name=table),
                self._adapter,
            )

    def _stage(
        self, table: str, rows: list[dict[str, Any]], columns: tuple[str, ...],
    ) -> None:
        """Insert staged rows through the table's bulk insert (backlog 753).

        Args:
            table: The staging table, unqualified.
            rows: What to insert. Empty is a legitimate result, not an error.
            columns: The column order the rows are written in.
        """
        if not rows:
            return
        DatabaseTable.bulk_insert(
            self._connection,
            DatabaseObjectIdentity(connection="", catalog="", schema=STAGE_SCHEMA, name=table),
            rows,
            list(columns),
            self._adapter,
        )

    def _call(self, binding: str, parent_batch_step_id: Any) -> None:
        """Invoke the promotion through the ``code`` map (#541): governed, logged, indexed.

        Args:
            binding: The binding's name in the ``code`` map.
            parent_batch_step_id: The step the routine records its own beneath (#270).
        """
        ProcedureMap.resolve(
            self._connection, get_procedure_map(self._ctx, _MAP), _MAP, binding,
        ).call(self._connection, {"batch_step_id": parent_batch_step_id}, self._run_log)
