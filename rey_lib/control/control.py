"""The control database, as one object.

``Control`` is the sole runtime control API. It owns the resolved procedure map
named by ``control.procedure_map``, the runtime batch state, and nothing else.

What it owns
------------
- the resolved ``control`` procedure map, taken off the context at construction
- ``batch_id`` and ``batch_step_id``, the runtime state of control persistence
- the control behaviour settings read at call time

What it does not own
--------------------
- ``run_id``. Execution identity is established at the launch boundary through
  ``rey_lib.run`` and read from the context; a control object that could set it
  would be a second minting site.
- the connection's lifecycle, logging behaviour, launch decisions, and any
  provider-specific database logic, all of which stay where they already are.

Binding target
--------------
Control passes *itself* as the procedure map's ``run_ctx``, so a binding's
``output.load_to_ctx`` writes results onto Control rather than onto the
application context. That is what keeps ``batch_id`` off ``ctx`` without
Control naming the field: the map still declares where a routine's result
lands, and Control is merely the object it lands on.

Attribute lookups Control does not answer fall through to the context it was
built from, so a binding declaring an input Control does not hold resolves
exactly as it did before.
"""

from __future__ import annotations

import json
import os
from typing import Any, Mapping, Optional, Sequence

from rey_lib.db.connection import shared_connection, connection_owner
from rey_lib.db.procedure_map import (
    ProcedureMap, get_procedure_map, resolve_routine_binding,
)
from rey_lib.errors.error_utils import AppError, ConfigError, DatabaseError, StateError
from rey_lib.logs import AppLogger

__all__ = ["Control"]

_logger = AppLogger(__name__)

#: The batch status recorded when nobody said how the run ended. Distinct from
#: success and from failure on purpose: a process that was collected without
#: reporting an outcome did not succeed and did not fail, and calling it either
#: would be inventing the answer.
_UNKNOWN_OUTCOME = "unknown"

#: control.file_manifest's columns, in the table's order, and the name each has
#: in the flat projection f_file_manifest_get returns (control.transform_flat_vw,
#: backlog 618). Six are renamed there because the projection uses the plain
#: name for the WORKING MUTATION's fact: its `path`, `data_profile_key` (the
#: file type's profile) and `batch_step_id` are not the manifest's. Reading the
#: plain names off a flat row would return those, with no error.
_FILE_MANIFEST_COLUMNS: tuple[tuple[str, str], ...] = (
    ("file_manifest_id", "file_manifest_id"),
    ("path", "manifest_path"),
    ("file_name", "file_name"),
    ("base_name", "base_name"),
    ("file_extension", "file_extension"),
    ("checksum_sha256", "checksum_sha256"),
    ("size_bytes", "size_bytes"),
    ("source_name", "source_name"),
    ("evidence", "evidence"),
    ("producer", "manifest_producer"),
    ("created_ts", "inventoried_ts"),
    ("last_updated_ts", "manifest_updated_ts"),
    ("data_profile_key", "manifest_data_profile_key"),
    ("installation_id", "installation_id"),
    ("file_type_id", "file_type_id"),
    ("batch_step_id", "manifest_batch_step_id"),
)


def _stored_row(answer: Any, key: str, action_name: str) -> dict[str, Any]:
    """The stored row a config procedure answered (its jsonb), checked for its key.

    Raises:
        ConfigError: When the procedure answered no row carrying a positive ``key``.
    """
    if isinstance(answer, str):
        answer = json.loads(answer)
    if not isinstance(answer, Mapping) or not isinstance(answer.get(key), int) or answer[key] <= 0:
        raise ConfigError(f"control: '{action_name}' did not answer its stored row.")
    return dict(answer)


def _connection_rows(answer: Any) -> list[dict[str, Any]]:
    """The connection rows config.p_connection_get answered (its jsonb array) (#1617).

    Raises:
        ConfigError: When the procedure answered something other than an array of rows.
    """
    if isinstance(answer, str):
        answer = json.loads(answer)
    if not isinstance(answer, list) or not all(isinstance(row, Mapping) for row in answer):
        raise ConfigError("control: 'get_config_connections' did not answer its connection rows.")
    return [dict(row) for row in answer]


def _name_of(record: Any) -> str:
    """Return a config record's name, namespace or mapping."""
    value = getattr(record, "name", None)
    if value is None and isinstance(record, dict):
        value = record.get("name")
    return str(value or "")


# Runtime operations whose existing routine grants allow the data_engine login.
# The routine inputs a binding of insert_ai_conversation_message must map for an exchange to
# be recorded in one call. A map without them would drop the answer silently (#3031).
_EXCHANGE_INPUTS = frozenset({
    "p_answer_content", "p_answer_profile_key", "p_answer_task_key",
    "p_answer_engine_key", "p_answer_model_identifier", "p_exchange",
})

_DATA_ENGINE_ACTIONS = frozenset({
    "enrich_data_profile",
    "get_analysis_contract",
    "get_application_capabilities",
    "get_application_installations",
    "get_data_profile",
    "get_data_profile_field_status",
    "get_database_object_reach",
    "get_datafile_registry",
    "get_http_operation",
    "get_index_object",
    "get_index_object_search",
    "get_index_symbols_named",
    "get_index_symbols",
    "get_index_files",
    "get_index_database_objects",
    "get_index_members",
    "get_index_class_attributes",
    "get_index_parameters",
    "get_index_return_sites",
    "get_index_assignments",
    "get_index_comments",
    "get_index_definition_documentation",
    "get_index_claim_history",
    "get_index_approved_relationships",
    "get_index_relationships",
    "get_index_relationship_object_counts",
    "get_index_relationship_file_counts",
    "get_index_edge_details",
    "get_index_producer_relationships",
    "get_index_database_members",
    "get_index_database_references",
    "get_index_database_reference_counts",
    "get_index_database_bindings",
    "get_index_attribute_references",
    "get_indexed_object",
    "get_indexed_object_reached_by_code",
    "get_indexed_object_related",
    "get_map_layout",
    "get_object_map_application",
    "get_object_map_area_links",
    "get_object_map_areas",
    "get_object_map_claims",
    "get_object_map_column_focus",
    "get_object_map_column_lineage",
    "get_object_map_edge_evidence",
    "get_object_map_flow_commands",
    "get_object_map_flow_operations",
    "get_object_map_flow_requests",
    "get_object_map_flow_steps",
    "get_object_map_flows",
    "get_object_map_placements",
    "get_object_map_relationships",
    "get_object_map_structure_children",
    "get_object_map_structure_governance",
    "get_object_map_structure_links",
    "get_object_map_table_context",
    "get_reference",
    "get_workflow",
    "insert_data_profile",
    "insert_data_profile_field",
    "list_transform_targets",
    "maintain_transform",
    "save_map_layout",
    "save_transform_target",
    "update_transform_columns",
    "update_transform_query_sql",
})


def _this_process() -> tuple[Optional[str], Optional[str]]:
    """This process's domain and start time, or neither where they cannot be read."""
    from rey_lib.run.process import Process

    identity = Process.identity(os.getpid())
    if identity is None or not identity[1]:
        return None, None
    return identity


class Control:
    """Runtime access to the control database through its procedure map."""

    def __init__(self, ctx: Any) -> None:
        """Take ownership of the control procedure map, and start the batch.

        The map is resolved once, retained here, and removed from
        ``ctx.procedure_maps``. Removing it is the point: while it stayed on the
        context, anything holding the context could reach control routines
        without going through this object.

        **A Control that exists has a batch.** Starting it is the last thing
        construction does, so there is no moment at which a caller holds one of
        these with no batch bound. Making it a separate call afterwards is what
        let a workflow step reach ``f_batch_step_start`` with a null batch_id:
        the caller that was meant to make the call did make it, and it was
        vetoed by a setting, and nothing noticed until the insert refused.

        Raises
        ------
        ConfigError
            When no control procedure map is named or it declares SQL bindings.
        StateError
            When the batch could not be started. Construction does not complete
            without one.
        """
        self._ctx = ctx
        # Bound by the batch this constructor starts, and by nothing else. It
        # was seeded from ``ctx.batch_id`` so a Control could continue someone
        # else's batch; that cannot coexist with the rule above, because a
        # borrowed batch_id comes with no root step and leaves construction
        # unable to bind one. Parent and child are related through
        # parent_batch_step_id, which is the mechanism for it.
        self.batch_id: Optional[int] = None
        # The root step p_batch_start returned, retained until the batch ends.
        # Held separately from the open step because closing a step clears that
        # one, and an application step still has to know what it hangs from --
        # the alternative is making the database rediscover which step was this
        # batch's original root on every call.
        self.batch_root_step_id: Optional[int] = None
        # The application step currently open, or None between steps.
        self.batch_step_id: Optional[int] = None
        # Set by the RunLog that adopts this Control. Control persists on that
        # run log's behalf, so the SQL it runs is instrumented against it. None
        # until adopted, which is the case for the optional capabilities that
        # are not part of run-log persistence.
        self.run_log: Any = None
        # Whether this execution started the batch, so completion knows whether
        # ending it is its business. A batch may hold several runs; closing one
        # because a single run finished would close it under the others.
        self.owns_batch: bool = False
        #: How the run ended, set by the run boundary just before collection.
        #: A fact, not an instruction -- Control closes its own batch and this
        #: is the only thing it cannot work out for itself. None means nobody
        #: said, which is what a process that vanished looks like.
        self.run_outcome: Optional[str] = None
        control_cfg = getattr(ctx, "control", None)
        map_name = getattr(control_cfg, "procedure_map", None)
        if not map_name:
            raise ConfigError(
                "control: ctx.control.procedure_map is not set. The routine "
                "contract for control database calls must be named."
            )
        self._map_name = str(map_name)
        self._map = get_procedure_map(ctx, self._map_name)
        self._refuse_sql_bindings()
        # Each action this object calls, resolved from the owned map on first
        # use and held for its lifetime (backlog 822).
        self._procedures: dict[str, ProcedureMap] = {}
        self._database_control = False
        self.connection = self._initialize_connection()

        # Only the named map is taken; other maps stay for their own owners.
        maps = list(getattr(ctx, "procedure_maps", None) or [])
        ctx.procedure_maps = [m for m in maps if _name_of(m) != self._map_name]

        # LAST, because it needs everything above: the connection to run on and
        # the map to find p_batch_start in.
        self.start_batch(
            batch_name=str(getattr(ctx, "operation", None)
                           or getattr(ctx, "app_name", None) or "run"),
        )
        if self.batch_id is None or self.batch_step_id is None:
            raise StateError(
                "control: the batch was not started, so this Control has "
                "nothing for governed work to hang from. Every governed "
                "routine opens a step beneath a parent and f_batch_step_start "
                "refuses without one, so failing here is the difference "
                "between naming the cause and a null batch_id four calls away."
            )

    def close(self) -> None:
        """Release this object's references at runtime collection.

        Explicit rather than inherited from ``__getattr__``, which would send
        ``close`` to the context and fail the whole teardown.

        It does not close the connection: ``Connection`` owns the handle and is
        collected in its own right, and closing a shared handle here would take
        it from every other consumer. What ends here is this object's part --
        the batch state it held and the run log it served.

        THIS IS THE BATCH SHUTDOWN PATH, and the only one. A Control that owns
        an open batch closes it here: the open child step, then the root that
        ``p_batch_start`` left RUNNING and nothing else closes, then the batch
        itself. Nothing in the run boundary ends a batch -- it sets
        ``run_outcome`` and lets collection do the rest, so there is one place
        a batch can be closed rather than two that must agree.

        The outcome is a fact this object cannot work out for itself. Without
        one the batch closes as ``unknown``, which is neither success nor
        failure because a Control collected without being told is neither.

        A Control that does NOT own the batch ends nothing. ``finish_batch``
        holds that rule; a batch grouping several runs must not be closed
        because one of their Controls was collected.

        Teardown is not a guarantee. A hard-killed process runs no cleanup at
        all, and the batch stays RUNNING -- which is the accurate record of a
        process that vanished.
        """
        if self.batch_id is not None and self.owns_batch:
            try:
                self.finish_batch(
                    self.run_outcome or _UNKNOWN_OUTCOME,
                    message=None if self.run_outcome else
                            "the run boundary recorded no outcome",
                )
            except Exception as exc:  # noqa: BLE001
                self._record_close_failure(exc)
        self.batch_id = None
        self.batch_step_id = None
        self.batch_root_step_id = None
        self.owns_batch = False
        self.run_log = None
        self.connection = None

    def __del__(self) -> None:
        """Close the batch when this object is destroyed.

        The other half of the rule construction states: a Control that exists
        has a batch, and a Control that stops existing closes it. Nothing has
        to remember to -- ``close()`` had exactly one production caller,
        ``app_runtime`` through ``collect_runtime``, so the four sites that
        build a Control outside the launch boundary left a batch and its root
        step RUNNING for ever.

        WHAT THIS PROMISES, AND WHAT IT DOES NOT:

        - any owning Control that reaches destruction closes its batch,
          wherever it was built
        - a registered Control still closes deterministically through
          ``collect_runtime``; that path is unchanged and is still the ordered
          one
        - an unregistered Control no longer depends on its caller remembering
        - timing is ordinary Python object lifetime. It is NOT a lifecycle
          guarantee, and nothing should be written as though it were. A
          hard-killed process runs no destructor and leaves its batch RUNNING,
          which is the accurate record of a process that vanished.

        Delegates rather than duplicating: ``close()`` remains the single
        implementation of batch shutdown, and is safe to call twice because it
        clears ``batch_id`` and ``finish_batch`` returns early without one.
        """
        # THE ONE PLACE AN ERROR HAS NOWHERE TO GO. An exception leaving
        # __del__ cannot be handled by a caller -- there is none -- so Python
        # prints and discards it, and during interpreter shutdown it obscures
        # whatever actually ended the run. Two cases reach here and neither is
        # hypothetical: __init__ now raises (ConfigError, StateError), and
        # __del__ still runs on the half-built object; and at shutdown the
        # module globals close() reads may already be None.
        #
        # This is not a general swallow. close() goes on recording ordinary
        # close failures through the run log, in _record_close_failure. What
        # is caught here is only what that path could not route anywhere --
        # including the case where the run log itself is already gone.
        try:
            self.close()
        except BaseException:  # noqa: BLE001
            pass

    def _record_close_failure(self, exc: BaseException) -> None:
        """Report a batch that would not close, then let teardown continue.

        Handled here, so reported here, through AppError (rule 79). Not
        re-raised: destruction raising would fail a collection that is
        releasing everything else correctly, and would replace whatever error
        ended the run with one about bookkeeping.
        """
        error = exc if isinstance(exc, AppError) else AppError(
            f"unexpected {type(exc).__name__}")
        if error is not exc:
            error.__cause__ = exc
        error.report(f"closing batch {self.batch_id} at teardown", source=__name__)

    def __getattr__(self, name: str) -> Any:
        """Fall through to the context for anything Control does not hold.

        A procedure map binding may name any Rey value as an input. Control
        holds the batch state and the context holds the rest, so an input this
        object does not answer resolves where it always did.
        """
        # __getattr__ runs only when normal lookup fails, so this cannot shadow
        # batch_id or batch_step_id.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self.__dict__["_ctx"], name)

    # -- map ownership ------------------------------------------------------

    @property
    def procedure_map(self) -> Any:
        """The resolved map this object owns."""
        return self._map

    @property
    def procedure_map_name(self) -> str:
        """The name the map was resolved under."""
        return self._map_name

    def _refuse_sql_bindings(self) -> None:
        """Refuse a control map that declares SQL bindings.

        The control database is written through stored routines and nothing
        else. ``sql_bindings`` carry SQL text the generic executor runs
        directly, which is legitimate for application databases and never for
        this one: it would put an INSERT into a control table in a
        configuration file, outside the routines that own those tables.
        """
        bindings = getattr(self._map, "sql_bindings", None)
        if bindings is None and isinstance(self._map, dict):
            bindings = self._map.get("sql_bindings")
        if bindings:
            names = [_name_of(b) or str(b) for b in bindings]
            raise ConfigError(
                f"control: procedure map '{self._map_name}' declares sql_bindings "
                f"({', '.join(names)}). The control database is written through "
                "stored routines only; move the statement into a routine and "
                "declare it under routine_bindings."
            )

    # -- connection ---------------------------------------------------------

    def _connection_name(self) -> Optional[str]:
        """Return the connection the control database is reached through, or None.

        ``control.connection`` names it, beside the procedure map it is used
        with. It is not read from the map itself: a map is a routine contract
        and says nothing about which database those routines run on.

        It used to be read from ``logging.db_connection``, which was right while
        Control existed only to persist run-log records. Control is a launch
        dependency now -- every run is recorded in ``control.run_manifest``
        before logging opens -- so an installation that logs to JSONL and never
        sets a logging connection still reaches the control database, through
        the key that describes it. ``logging.db_connection`` keeps its own job:
        it says where run *records* go when the run store is a database.
        """
        control_cfg = getattr(self._ctx, "control", None)
        if control_cfg is None:
            return None
        name = getattr(control_cfg, "connection", None)
        if name is None and isinstance(control_cfg, dict):
            name = control_cfg.get("connection")
        return str(name) if name else None

    def _initialize_connection(self) -> Optional[Any]:
        """Read the installation definition on bootstrap, then release that handle."""
        owner = connection_owner()
        bootstrap = owner.bootstrap(self._ctx)
        if bootstrap is None:
            return self._resolve_connection()
        self.connection = bootstrap
        try:
            installation = getattr(self._ctx, "installation", None)
            if installation is None:
                raise ConfigError("control: bootstrap requires an installation.")
            self.set_installation(installation.name)
            name = self._connection_name()
            matches = [row for row in self.config_connection_list() if row.get("name") == name]
            if len(matches) != 1:
                raise ConfigError(
                    f"control: expected one database-backed '{name}' connection "
                    f"for installation '{installation.name}'."
                )
            connection = owner.runtime_control(self._ctx, name, matches[0])
            self._database_control = True
            return connection
        finally:
            bootstrap.close()

    def _resolve_connection(self) -> Optional[Any]:
        """Take the shared Connection this control database is reached through.

        Asked for by name, so Control references the same instance every other
        consumer of that name holds. It resolves the object, never a config:
        opening, reuse and closing belong to Connection.

        An unconfigured name answers None rather than raising. Control's
        optional capabilities are allowed to be unavailable, and the required
        path reports that through ``_handle``.
        """
        name = self._connection_name()
        if not name:
            return None
        try:
            return shared_connection(self._ctx, name)
        except ConfigError:
            return None

    def _handle(self, required: bool = False) -> Optional[Any]:
        """Return the shared connection's live handle, or None when unusable.

        The handle is opened by Connection on first use and reused after.
        Control never closes it: the object is shared, and a consumer closing
        it would take the handle from every other holder.
        """
        if self.connection is None:
            if required:
                raise ConfigError(
                    "control: no connection for run-log persistence. "
                    "logging.db_connection must name a connection in connections."
                )
            self._mark_unavailable("control connection not found")
            return None
        try:
            return self.connection.handle()
        except Exception as exc:  # noqa: BLE001
            if required:
                raise DatabaseError(
                    f"control: could not open the run-store connection — {exc}"
                ) from exc
            self._mark_unavailable(str(exc))
            return None

    # -- availability -------------------------------------------------------

    def _is_enabled(self) -> bool:
        """Return True if control.enabled is set.

        The flag governs the optional control capabilities -- artifacts,
        contracts, config snapshots, run_logged_sql -- and never run-log
        persistence. ``logging.run_store`` is authoritative for that, so a
        required call ignores this: an operator who selected the database as a
        run-log destination has already said it must be written, and a second
        switch able to veto that is the disagreement this separation removes.
        """
        control_cfg = getattr(self._ctx, "control", None)
        if control_cfg is None:
            return False
        return bool(getattr(control_cfg, "enabled", False))

    def _is_available(self) -> bool:
        """Return True if control is enabled and has not been marked unavailable."""
        if not self._is_enabled():
            return False
        return bool(getattr(self._ctx, "control_available", True))

    def _mark_unavailable(self, reason: str) -> None:
        """Mark control unavailable and log why.

        Raises DatabaseError only when control.behavior.fail_app_on_control_error
        is set.
        """
        self._ctx.control_available = False
        _logger.warning("control: control database unavailable — %s", reason)

        behavior = getattr(getattr(self._ctx, "control", None), "behavior", None)
        if behavior and getattr(behavior, "fail_app_on_control_error", False):
            raise DatabaseError(f"control: control database unavailable — {reason}")

    def provider(self) -> Optional[str]:
        """Return the configured control DB provider name, or None if disabled."""
        if not self._is_enabled():
            return None
        return self.connection.provider if self.connection else None

    # -- identity (read, never minted) --------------------------------------

    @property
    def installation_id(self) -> Optional[int]:
        """Which installation's rows this control database is being asked for.

        A property for the same reason ``run_id`` below is one: a procedure-map
        binding resolves an unsupplied input by attribute, so
        ``input: {p_installation_id: installation_id}`` reads it off this object
        and no call site has to pass it. That matters here more than it does for
        ``run_id``: the selectors are reached through ``call_rows``, which six
        production call sites in file_operator invoke with a *configured*
        binding name and -- in four of the six -- no values at all. Which
        binding answers and what it takes belongs to the procedure map, not to
        the caller, so the id cannot come from there without undoing that.

        Supplying it once here rather than at each call site is also what keeps
        it to one rule: six copies of the same lookup is the mechanism missing.

        Unlike ``run_id`` this does **not** raise when absent. A context with no
        installation is an ordinary state -- a standalone CLI run has none -- and
        the routines themselves refuse a NULL, which is the one place the
        refusal cannot be bypassed by whatever binds to them.
        """
        return getattr(
            getattr(self._ctx, "installation", None), "installation_id", None
        )

    @property
    def run_id(self) -> Any:
        """Return the execution's run identity, refusing when absent.

        Read from the context, never created here. Identity is the manifest's
        ``run_manifest_id``, established at the launch boundary when the run was
        recorded; control does not reach upward to have one made.

        Returned as it is held, not stringified. It is an integer key, and a
        string copy of it would not match the column it is written to.

        A property because a procedure-map binding resolves an unsupplied input
        by attribute: ``input: {p_run_id: run_id}`` reads ``run_id`` off this
        object, and as a method that handed the driver a bound method --
        "can't adapt type 'method'" -- rather than the identity. Seven bindings
        declare it and were safe only because every caller passed the value
        explicitly.
        """
        run_id = self.__dict__.get("_run_id") or getattr(self._ctx, "run_id", None)
        if not run_id:
            raise ConfigError(
                "control: no run identity on the context. A run is identified at "
                "its launch boundary by recording it, before any other control "
                "DB interaction."
            )
        return run_id

    @run_id.setter
    def run_id(self, value: Any) -> None:
        """Take the identity the run manifest generated.

        Control is both the object that reads run identity and the object the
        map writes it onto: ``create_run_manifest`` declares
        ``output.load_to_ctx: run_id`` and the map sets that attribute on its
        binding target, which is this object. Control is built before the run
        exists -- the run is created *through* it -- so a getter alone made the
        launch boundary fail on its own result.

        Still mints nothing. The value is the one the database generated.

        Held under ``_run_id`` because :meth:`__getattr__` refuses names
        beginning with an underscore rather than falling through to the
        context, so a context attribute cannot shadow the slot.
        """
        self.__dict__["_run_id"] = value

    def run_timestamp(self) -> str:
        """Return the filename-safe run timestamp, refusing when absent."""
        value = getattr(self._ctx, "run_timestamp", None)
        if not value:
            raise ConfigError(
                "control: no run_timestamp on the context. Run identity is "
                "established at the launch boundary through rey_lib.run."
            )
        return str(value)

    # -- dispatcher ---------------------------------------------------------

    def _action_handle(self, action_name: str, required: bool) -> Any:
        if getattr(self, "_database_control", False) and action_name in _DATA_ENGINE_ACTIONS:
            try:
                return connection_owner().configured_consumer(self._ctx, "data_engine").handle()
            except (ConfigError, DatabaseError):
                if required:
                    raise
                _logger.warning("control: data_engine unavailable for '%s'", action_name)
                return None
        return self._handle(required=required)

    def _call(self, action_name: str, variables: dict[str, Any],
              required: bool = False, *, logged: bool = True) -> Optional[Any]:
        """Execute one control routine through the owned map.

        Two failure contracts, chosen by the caller. ``required=False`` is the
        historical one for the optional capabilities: catch everything, mark
        control unavailable, return None, and let the application continue.
        ``required=True`` is for run-log persistence, where the destination was
        explicitly configured, so a missing configuration, an unopenable
        connection or a failing routine is an error. It also ignores
        ``control.enabled``, which governs the optional capabilities and must
        not veto a destination logging was configured to use.

        Result placement belongs to the map. ``run_ctx=self`` makes this object
        the binding target, so ``output.load_to_ctx`` writes onto Control.

        ``logged`` False is the run log's own persistence (#1989): the call is
        made with no run log, so it produces no record that would itself need
        persisting.
        """
        if not required and not self._is_available():
            return None

        conn = self._action_handle(action_name, required)
        if conn is None:
            return None

        try:
            result = self._procedure(action_name, conn, logged=logged).call(
                conn, variables, self.run_log if logged else None, run_ctx=self,
                logged=logged,
            )
            outputs = result.get("outputs") or {}
            return next(iter(outputs.values()), None)
        except (ConfigError, DatabaseError) as exc:
            # The existing error type carries the cause; a required call
            # re-raises rather than wrapping, so no second hierarchy appears.
            if required:
                raise
            self._mark_unavailable(str(exc))
            return None
        except Exception as exc:  # noqa: BLE001
            if required:
                raise DatabaseError(
                    f"control: required routine '{action_name}' failed — {exc}"
                ) from exc
            self._mark_unavailable(f"unexpected error in '{action_name}': {exc}")
            return None
        # No close: the Connection is shared and outlives this call. Its
        # lifetime belongs to runtime shutdown, not to one control routine.

    def _procedure(self, action_name: str, conn: Any, *, logged: bool = True) -> ProcedureMap:
        """The resolved action, from the map this object owns (backlog 822).

        Resolved once, on first use, and held for this object's lifetime: the
        map is never read again to call it. Nothing is cached when resolution
        fails, so the next call tries again. ``logged`` False resolves without
        diagnostic records, as the call it serves is made (#1989).
        """
        procedure = self._procedures.get(action_name)
        if procedure is None:
            procedure = ProcedureMap.resolve(conn, self._map, self._map_name, action_name,
                                             logged=logged)
            self._procedures[action_name] = procedure
        return procedure

    def _call_rows(self, action_name: str, variables: dict[str, Any],
                   required: bool = False) -> list[dict[str, Any]]:
        """Execute one mapped routine that returns rows, and return them.

        The same call as :meth:`_call` with a different result to carry. A
        routine bound ``dataset_result`` puts its rows under ``rows`` and leaves
        ``outputs`` empty, so a scalar-shaped reader would silently return None
        for every row it fetched.

        Kept separate rather than widening ``_call``'s return: every existing
        caller of ``_call`` expects one value or None, and a union return would
        push the discrimination into each of them.
        """
        if not required and not self._is_available():
            return []

        conn = self._action_handle(action_name, required)
        if conn is None:
            return []

        try:
            result = self._procedure(action_name, conn).call(
                conn, variables, self.run_log, run_ctx=self,
            )
            return list(result.get("rows") or [])
        except (ConfigError, DatabaseError):
            if required:
                raise
            self._mark_unavailable(f"routine '{action_name}' failed")
            return []
        except Exception as exc:  # noqa: BLE001
            if required:
                raise DatabaseError(
                    f"control: required routine '{action_name}' failed — {exc}"
                ) from exc
            self._mark_unavailable(f"unexpected error in '{action_name}': {exc}")
            return []

    # -- batch --------------------------------------------------------------

    def start_batch(self, batch_name: str, owner_app_name: Optional[str] = None,
                    context_jsonb: Optional[dict[str, Any]] = None) -> Optional[int]:
        """Start a batch and its root step, binding both. Returns ``batch_id``.

        A batch is a grouping identity: it contains runs and is not one of them.
        Neither ``run_id`` nor ``pipeline_name`` is supplied -- a batch carrying
        one execution's identity was the encoded assumption that a batch *is* a
        run, and a pipeline is one kind of thing a batch may group rather than a
        property of grouping itself.

        Starting a batch creates its root step in the same operation, so a
        batch never exists without one. That step becomes the parent for work
        performed under the batch, which is why both ids are bound here.

        **No ``required`` parameter, because there is nothing to decide.** This
        is what construction does, not a capability a configuration may switch
        off; it goes to the database. It took the optional path once, and
        ``control.enabled`` -- which is false in every installation and governs
        artifacts, contracts and config snapshots -- silently returned before
        any SQL was sent.
        """
        # CALLED ONCE, BY __init__. There is no reuse branch: a Control that
        # found a batch already bound used to adopt it and start none, which is
        # the shape that let one exist with no root step of its own.
        rows = self._call_rows("start_batch", {
            "batch_name":      batch_name,
            "owner_app_name":  owner_app_name or getattr(self._ctx, "app_name", None),
            "context_jsonb":   context_jsonb,
            # Explicit: resolving this from the context would find Control's own
            # run_id method and bind the method object as a parameter.
            "run_id":          getattr(self._ctx, "run_id", None),
        }, required=True)
        if not rows:
            return None
        self.batch_id = rows[0].get("o_batch_id")
        self.batch_root_step_id = rows[0].get("o_batch_step_id")
        self.batch_step_id = self.batch_root_step_id
        # This Control started it, so this Control closes it. Ownership is
        # recorded here rather than inferred later from whether a run object
        # happens to exist.
        self.owns_batch = True
        return self.batch_id

    def finish_batch(self, status: str, message: Optional[str] = None) -> None:
        """Close what is open, innermost first, then end the batch.

        The shutdown half of the lifecycle whose startup is :meth:`start_batch`.
        Three things in order, because a parent cannot be closed before its
        children:

        1. any step still open beneath the root
        2. the ROOT step, which nothing else closes -- ``p_batch_start`` creates
           it ``RUNNING`` and leaves it that way for the life of the batch
        3. the batch

        Step 2 is the one that is easy to miss. The root is not a marker that
        closes itself; it stays open deliberately, because a parent carrying a
        completed_at earlier than the steps beneath it would read as finished
        while work was still running under it.

        Does nothing when no batch is open, or when this Control did not start
        the one that is -- a batch may group several runs, and ending it because
        one of them finished would close it under the others. Calling it twice
        is safe.

        **No ``required`` parameter, for the reason :meth:`start_batch` has
        none.** Construction always opens a batch, so teardown always closes
        one; a setting able to veto only this half would leave every batch and
        every root step RUNNING for the life of the database.
        """
        if self.batch_id is None or not self.owns_batch:
            return
        if self.batch_step_id is not None and self.batch_step_id != self.batch_root_step_id:
            self.end_step(status=status, message=message, required=True,
                          batch_step_id=self.batch_step_id)
        if self.batch_root_step_id is not None:
            self.batch_step_id = self.batch_root_step_id
            self.end_step(status=status, message=message, required=True,
                          batch_step_id=self.batch_root_step_id)
        self.end_batch(
            status=status,
            error_message=None if status == "success" else (message or status),
        )

    def end_batch(self, status: str, error_message: Optional[str] = None,
                  context_jsonb: Optional[dict[str, Any]] = None) -> None:
        """Mark the current batch complete and release its state.

        All three go together. A root left behind would be offered as the parent
        for the next batch's steps, putting them under a step belonging to a
        batch that has already ended.

        Ends the batch alone. :meth:`finish_batch` is what closes the steps
        beneath it first, and is what a shutdown calls.
        """
        self._call("end_batch", {
            "batch_id":      self.batch_id,
            "status":        status,
            "error_message": error_message,
            "context_jsonb": context_jsonb,
        }, required=True)
        self.batch_id = None
        self.batch_root_step_id = None
        self.batch_step_id = None

    # -- steps --------------------------------------------------------------

    def start_step(self, step_name: str, step_sequence: Optional[int] = None,
                   step_type: Optional[str] = None, app_name: Optional[str] = None,
                   git_commit_hash: Optional[str] = None,
                   parent_batch_step_id: Optional[int] = None,
                   context_jsonb: Optional[dict[str, Any]] = None,
                   call_text: Optional[str] = None,
                   required: bool = False) -> Optional[int]:
        """Register a batch step; the map binds the id onto ``batch_step_id``.

        Carries the canonical ``run_id`` so a batch containing several runs can
        still say which execution produced this step.

        ``call_text`` is what this step ran, recorded so it can be read back.
        An application step often has no SQL to show, and NULL is the honest
        answer there; the routines that render their own invocation fill it in
        for themselves.
        """
        return self._call("start_step", {
            "batch_id":             self.batch_id,
            "run_id":               getattr(self._ctx, "run_id", None),
            "step_sequence":        step_sequence,
            "step_name":            step_name,
            "step_type":            step_type,
            "app_name":             app_name or getattr(self._ctx, "app_name", None),
            "git_commit_hash":      git_commit_hash,
            # Application steps are siblings under the batch root, so the
            # fallback is the retained root and not the step that happens to be
            # open. Nesting one application step inside another is done by
            # naming the parent, never by leaving it out.
            "parent_batch_step_id": (parent_batch_step_id
                                     if parent_batch_step_id is not None
                                     else self.batch_root_step_id),
            "context_jsonb":        context_jsonb,
            "call_text":            call_text,
        }, required=required, logged=False)

    def end_step(self, status: str, message: Optional[str] = None,
                 metrics_jsonb: Optional[dict[str, Any]] = None,
                 context_jsonb: Optional[dict[str, Any]] = None,
                 required: bool = False, *, batch_step_id: Optional[int]) -> None:
        """Mark the step ``batch_step_id`` complete.

        The caller names the step it opened (#1989): steps of a parallel group are
        open at once, so the one this Control opened last is not the one ending.
        """
        self._call("end_step", {
            "batch_id":      self.batch_id,
            "batch_step_id": batch_step_id,
            "status":        status,
            "message":       message,
            "metrics_jsonb": metrics_jsonb,
            "context_jsonb": context_jsonb,
        }, required=required, logged=False)

    # -- events -------------------------------------------------------------

    def log_event(self, severity: str, event_name: str, message: str,
                  event_jsonb: Optional[dict[str, Any]] = None,
                  required: bool = False) -> None:
        """Write one control log event.

        Carries ``run_id`` whether or not a step is open, so events from
        different runs sharing a batch stay distinguishable when
        ``batch_step_id`` is null.
        """
        self._call("log_event", {
            "batch_id":      self.batch_id,
            "batch_step_id": self.batch_step_id,
            "run_id":        getattr(self._ctx, "run_id", None),
            "severity":      severity,
            "event_name":    event_name,
            "message":       message,
            "event_jsonb":   event_jsonb,
        }, required=required)

    def write_run_log_record(
        self, *, run_id: Any, parent_run_log_id: Optional[int],
        nest_level: int, record_type: str, record_group: str,
        record_schema_version: int,
        record_subgroup: Optional[str] = None, message: Optional[str] = None,
        app: Optional[str] = None, workflow_name: Optional[str] = None,
        pipeline_name: Optional[str] = None, step_id: Optional[str] = None,
        step_name: Optional[str] = None, step_sequence: Optional[int] = None,
        correlation_id: Optional[str] = None, parent_run_id: Optional[Any] = None,
        subject_type: Optional[str] = None, subject_id: Optional[str] = None,
        subject_name: Optional[str] = None, pipeline_id: Optional[str] = None,
        workflow_id: Optional[str] = None,
        status: Optional[str] = None, path: Optional[str] = None,
        file_id: Optional[int] = None, source_name: Optional[str] = None,
        checksum_sha256: Optional[str] = None, size_bytes: Optional[int] = None,
        exists: Optional[bool] = None, modified_at: Optional[str] = None,
        error_message: Optional[dict[str, Any]] = None,
        contains_sensitive_data: Optional[bool] = None,
        payloads: Optional[dict[str, Any]] = None,
        required: bool = False,
        batch_step_id: Optional[int] = None,
    ) -> Optional[int]:
        """Write one run-log record, and return the row's id.

        The database mints ``run_log_id`` and it is the record's only
        identity; ``parent_run_log_id`` is its only parent, null at the root.
        ``batch_step_id`` is correlation only -- it says the record was written
        inside a governed step, and it is null when none is open. It has no
        part in identity, order or parentage.

        ``payloads`` is every typed jsonb column with its value -- the one the
        record type selects, and None for the rest -- so a row's structure is
        what its record type says it is. Which column belongs to which record
        type is the run log's to know, not this object's; there is no generic
        field bucket either way.

        ``run_timestamp`` is not a parameter: the run's launch stamp belongs to
        the run, and ``run_id`` reaches it through control.run_manifest.

        ``created_ts`` is not a parameter. The database stamps it, so a writer
        cannot backdate a log record.

        ``contains_sensitive_data`` classifies the record's content and nothing
        more: the row is written whole either way. None means unclassified,
        which a reader must treat conservatively rather than as "not
        sensitive".

        The row's id is returned because a governed record points at it: the
        log record is written first, and the file mutation carries its id.

        ``batch_step_id`` is the step the record's Run opened (#1989), supplied by
        the writer; a process-level record has none and belongs to the batch root.
        The write is the run log's own persistence, so it is not itself recorded.
        """
        return self._call("write_run_log_record", {
            "run_id":                run_id,
            "parent_run_log_id":     parent_run_log_id,
            "nest_level":            nest_level,
            "record_type":           record_type,
            "record_group":          record_group,
            "record_subgroup":       record_subgroup,
            "message":               message,
            "app":                   app,
            "workflow_name":         workflow_name,
            "pipeline_name":         pipeline_name,
            "step_id":               step_id,
            "step_name":             step_name,
            "step_sequence":         step_sequence,
            "correlation_id":        correlation_id,
            "parent_run_id":         parent_run_id,
            "subject_type":          subject_type,
            "subject_id":            subject_id,
            "subject_name":          subject_name,
            "pipeline_id":           pipeline_id,
            "workflow_id":           workflow_id,
            "record_schema_version": record_schema_version,
            "status":                status,
            "path":                  path,
            "file_id":               file_id,
            "source_name":           source_name,
            "checksum_sha256":       checksum_sha256,
            "size_bytes":            size_bytes,
            "exists":                exists,
            "modified_at":           modified_at,
            "error_message":         error_message,
            # None is unclassified, and is written as NULL. A record that never
            # said is not a record that said no.
            "contains_sensitive_data": contains_sensitive_data,
            "batch_step_id":         (batch_step_id if batch_step_id is not None
                                      else self.batch_root_step_id),
            **dict(payloads or {}),
        }, required=required, logged=False)

    # -- config snapshots ---------------------------------------------------

    def save_config_snapshot(self, config_name: str, config_scope: Optional[str] = None,
                             config_format: Optional[str] = None,
                             config_hash: Optional[str] = None,
                             config_text: Optional[str] = None,
                             config_jsonb: Optional[dict[str, Any]] = None,
                             required: bool = False) -> Optional[int]:
        """Store a configuration snapshot against the current batch/step."""
        return self._call("save_config_snapshot", {
            "batch_id":      self.batch_id,
            "batch_step_id": self.batch_step_id,
            "config_name":   config_name,
            "config_scope":  config_scope,
            "config_format": config_format,
            "config_hash":   config_hash,
            "config_text":   config_text,
            "config_jsonb":  config_jsonb,
        }, required=required)

    # -- artifacts ----------------------------------------------------------

    def get_or_create_artifact(self, artifact_type: str, artifact_name: str,
                               metadata_jsonb: Optional[dict[str, Any]] = None,
                               required: bool = False) -> Optional[int]:
        """Resolve an artifact by type and name, creating it when absent."""
        return self._call("get_or_create_artifact", {
            "artifact_type":  artifact_type,
            "artifact_name":  artifact_name,
            "metadata_jsonb": metadata_jsonb,
        }, required=required)

    def register_artifact_version(self, artifact_id: int, version_number: Optional[int] = None,
                                  status: Optional[str] = None,
                                  body_format: Optional[str] = None,
                                  body_hash: Optional[str] = None,
                                  body_text: Optional[str] = None,
                                  source_uri: Optional[str] = None,
                                  metadata_jsonb: Optional[dict[str, Any]] = None,
                                  set_current: Optional[bool] = None,
                                  required: bool = False) -> Optional[int]:
        """Register one version of an artifact."""
        return self._call("register_artifact_version", {
            "artifact_id":    artifact_id,
            "version_number": version_number,
            "status":         status,
            "body_format":    body_format,
            "body_hash":      body_hash,
            "body_text":      body_text,
            "source_uri":     source_uri,
            "metadata_jsonb": metadata_jsonb,
            "set_current":    set_current,
        }, required=required)

    def register_batch_artifact(self, artifact_id: Optional[int] = None,
                                artifact_version_id: Optional[int] = None,
                                artifact_role: Optional[str] = None,
                                artifact_name: Optional[str] = None,
                                artifact_hash: Optional[str] = None,
                                artifact_uri: Optional[str] = None,
                                metadata_jsonb: Optional[dict[str, Any]] = None,
                                required: bool = False) -> Optional[int]:
        """Attach an artifact to the current batch/step."""
        return self._call("register_batch_artifact", {
            "batch_id":            self.batch_id,
            "batch_step_id":       self.batch_step_id,
            "artifact_id":         artifact_id,
            "artifact_version_id": artifact_version_id,
            "artifact_role":       artifact_role,
            "artifact_name":       artifact_name,
            "artifact_hash":       artifact_hash,
            "artifact_uri":        artifact_uri,
            "metadata_jsonb":      metadata_jsonb,
        }, required=required)

    # -- contracts ----------------------------------------------------------

    def get_or_create_contract(self, contract_name: str, contract_type: Optional[str] = None,
                               metadata_jsonb: Optional[dict[str, Any]] = None,
                               required: bool = False) -> Optional[int]:
        """Resolve an LLM contract by name, creating it when absent."""
        return self._call("get_or_create_contract", {
            "contract_name":  contract_name,
            "contract_type":  contract_type,
            "metadata_jsonb": metadata_jsonb,
        }, required=required)

    def register_contract_version(self, contract_id: int,
                                  version_number: Optional[int] = None,
                                  status: Optional[str] = None,
                                  contract_hash: Optional[str] = None,
                                  contract_md: Optional[str] = None,
                                  input_schema_jsonb: Optional[dict[str, Any]] = None,
                                  output_schema_jsonb: Optional[dict[str, Any]] = None,
                                  metadata_jsonb: Optional[dict[str, Any]] = None,
                                  set_current: Optional[bool] = None,
                                  required: bool = False) -> Optional[int]:
        """Register one version of an LLM contract."""
        return self._call("register_contract_version", {
            "contract_id":          contract_id,
            "version_number":       version_number,
            "status":               status,
            "contract_hash":        contract_hash,
            "contract_md":          contract_md,
            "input_schema_jsonb":   input_schema_jsonb,
            "output_schema_jsonb":  output_schema_jsonb,
            "metadata_jsonb":       metadata_jsonb,
            "set_current":          set_current,
        }, required=required)

    def start_contract_run(self, contract_id: Optional[int] = None,
                           contract_version_id: Optional[int] = None,
                           input_jsonb: Optional[dict[str, Any]] = None,
                           metrics_jsonb: Optional[dict[str, Any]] = None,
                           required: bool = False) -> Optional[int]:
        """Open a contract run against the current batch/step."""
        return self._call("start_contract_run", {
            "batch_id":            self.batch_id,
            "batch_step_id":       self.batch_step_id,
            "contract_id":         contract_id,
            "contract_version_id": contract_version_id,
            "input_jsonb":         input_jsonb,
            "metrics_jsonb":       metrics_jsonb,
        }, required=required)

    def end_contract_run(self, contract_run_id: int, status: str,
                         output_jsonb: Optional[dict[str, Any]] = None,
                         metrics_jsonb: Optional[dict[str, Any]] = None,
                         error_message: Optional[str] = None,
                         required: bool = False) -> None:
        """Close a contract run."""
        self._call("end_contract_run", {
            "contract_run_id": contract_run_id,
            "status":          status,
            "output_jsonb":    output_jsonb,
            "metrics_jsonb":   metrics_jsonb,
            "error_message":   error_message,
        }, required=required)

    def save_contract_review(self, contract_run_id: int, review_status: Optional[str] = None,
                             review_score: Optional[float] = None,
                             reviewer: Optional[str] = None,
                             review_notes: Optional[str] = None,
                             edited_output_jsonb: Optional[dict[str, Any]] = None,
                             improvement_notes: Optional[str] = None,
                             required: bool = False) -> Optional[int]:
        """Record a human review of a contract run."""
        return self._call("save_contract_review", {
            "contract_run_id":      contract_run_id,
            "review_status":        review_status,
            "review_score":         review_score,
            "reviewer":             reviewer,
            "review_notes":         review_notes,
            "edited_output_jsonb":  edited_output_jsonb,
            "improvement_notes":    improvement_notes,
        }, required=required)

    # -- logged SQL ---------------------------------------------------------

    def run_logged_sql(self, sql_text: str, sql_name: Optional[str] = None,
                       context_jsonb: Optional[dict[str, Any]] = None,
                       required: bool = False) -> None:
        """Run a statement through the control routine that logs it.

        The batch and the parent step are not passed here: the binding names
        them as inputs and the map resolves them off this object, which is
        where they already live.
        """
        self._call("run_logged_sql", {
            "sql_text":      sql_text,
            "sql_name":      sql_name,
            "context_jsonb": context_jsonb,
        }, required=required)

    # -- run manifest -------------------------------------------------------

    def resolve_installation(self, installation_key: str) -> Optional[int]:
        """Return the registry id for an installation key.

        Resolve, never create. An installation is a deliberate registration, so
        an unknown key raises inside the routine rather than minting one -- an
        installation created by a typo would silently partition every row
        written under it, which is the failure this whole line of work exists to
        prevent.

        ``required=True``: a context that names an installation and reaches a
        control database must be able to say which registration it is. Failing
        quietly would put the run back to being unattributable, which is what
        this replaced.
        """
        return self._call("resolve_installation", {
            "installation_key": installation_key,
        }, required=True)

    def set_installation(self, name: str) -> None:
        """Settle the selected installation's id onto the context, once.

        The one place a selected installation name becomes its registry id
        (backlog 887). ``_open_control`` calls it as soon as this Control exists,
        because the installation is chosen per request and is known by then;
        everything downstream -- ``Execution.start``, ``installation_id`` -- only reads
        the settled object and resolves nothing.

        Not in ``__init__``: the name is the caller's selection, not something a
        Control decides.

        An id the context already carries -- a child that inherited its parent's
        -- is not resolved again.

        Raises:
            ConfigError: If the context carries no installation, or one under a
                different name, or the binding returns no id.
        """
        installation = getattr(self._ctx, "installation", None)
        if installation is None or installation.name != name:
            raise ConfigError(
                f"control: cannot set installation {name!r}; the context carries "
                f"{getattr(installation, 'name', None)!r}."
            )
        if installation.installation_id is not None:
            return
        resolved = self.resolve_installation(name)
        if resolved is None:
            raise ConfigError(
                f"Resolving installation {name!r} returned no id. The control "
                "procedure map's 'resolve_installation' binding must name a "
                "routine that returns the id through an OUT parameter, bound "
                "result_mode: scalar_result."
            )
        installation.attach_installation_id(resolved)

    @property
    def process_domain(self) -> Optional[str]:
        """Where this process lives, recorded with each Run it creates (#3181)."""
        return _this_process()[0]

    @property
    def process_id(self) -> Optional[int]:
        """This process, recorded with each Run it creates (#3181)."""
        return os.getpid() if _this_process()[0] else None

    @property
    def process_started(self) -> Optional[str]:
        """When this process started, which tells it from a later one of its id."""
        return _this_process()[1]


    def create_run_manifest(self, subject_type: Optional[str] = None,
                            subject_id: Optional[str] = None,
                            subject_name: Optional[str] = None,
                            app_name: Optional[str] = None,
                            parent_run_id: Optional[int] = None,
                            settings: Optional[dict[str, Any]] = None,
                            started_at: Optional[str] = None,
                            status: str = "RUNNING",
                            required: bool = True) -> Optional[int]:
        """Record a starting run and return the id it now has.

        That id **is** the Run identity. Nothing supplies it: the manifest row
        generates it, and the value returned here is what the application
        carries as ``run_id`` for the rest of the execution.

        ``required`` defaults True, unlike the optional capabilities. A run that
        cannot be recorded has no identity, so there is nothing to continue as.

        Not idempotent. Calling this twice creates two runs, which is why a
        pipeline's step subprocesses inherit ``run_id`` instead of calling it.
        """
        return self._call("create_run_manifest", {
            "started_at":    started_at,
            "status":        status,
            "subject_type":  subject_type,
            "subject_id":    subject_id,
            "subject_name":  subject_name,
            "app_name":      app_name or getattr(self._ctx, "app_name", None),
            "parent_run_id": parent_run_id,
            "settings":      settings,
            # installation_id is deliberately absent: the binding declares
            # `p_installation_id: installation_id` and the map resolves it from
            # this object's property, as it does for run_id. Passing it here too
            # would be the same value supplied two ways, which is how the two
            # drift. The routine used to lift it out of p_settings instead, and
            # a routine can only lift what it is given -- 470 of 538 runs were
            # written with no installation because their callers put none there.
        }, required=required)

    def finish_run_manifest(self, run_id: int, status: str,
                            finished_at: Optional[str] = None,
                            required: bool = True) -> None:
        """Close a run: terminal status and when it ended, and nothing else.

        Settings were written at create and are not restated. Silent when the
        run is unknown -- finishing is teardown, and a raising teardown would
        mask whatever ended the run.
        """
        self._call("finish_run_manifest", {
            "run_id":      run_id,
            "status":      status,
            "finished_at": finished_at,
        }, required=required)

    def find_run_manifest(self, *, app_name: str = "", subject_type: str = "",
                          subject_id: str = "", status: str = "",
                          process_domain: Optional[str] = None, process_id: Optional[int] = None,
        limit: Optional[int] = None,
                          required: bool = True) -> list[dict[str, Any]]:
        """Return the recorded runs matching every criterion supplied.

        Reads rows and nothing else. Which runs are interesting, and what to do
        about them, is the caller's.

        ``required`` defaults True for the same reason ``get_run_manifest``
        does: ``control.enabled`` governs the optional capabilities and must
        not veto the run domain. With it false this returned no rows, and a run
        left open read as no run at all.
        """
        return self._call_rows("find_run_manifest", {
            "app_name":     app_name or None,
            "subject_type": subject_type or None,
            "subject_id":   subject_id or None,
            "status":       status or None,
            "parent_run_id": None,
            "started_from": None,
            "started_to":   None,
            "process_domain": process_domain,
            "process_id":   process_id,
            "limit":        limit,
        }, required=required)

    def get_run_manifest(self, run_id: int,
                         required: bool = True) -> Optional[dict[str, Any]]:
        """Return one run's durable record, or None when it was never recorded.

        This is what answers a poll once the live run is gone. It reads the row
        and nothing else -- no log file, no evidence projection -- because
        telling a caller the run is finished needs only the row.

        ``required`` defaults True, like create and finish. ``control.enabled``
        governs the optional capabilities -- artifacts, contracts, config
        snapshots -- and must not veto the run domain: with it false this
        returned no rows and every finished run read as one that was never
        recorded, which is the answer the manifest exists to stop.
        """
        rows = self._call_rows("get_run_manifest", {"run_id": run_id},
                               required=required)
        return rows[0] if rows else None

    # -- file manifest ------------------------------------------------------

    def inventory_file(self, path: str, file_name: str, base_name: str,
                       file_extension: str, checksum_sha256: str,
                       size_bytes: int, source_name: Optional[str] = None,
                       evidence: Optional[dict[str, Any]] = None,
                       producer: Optional[dict[str, Any]] = None,
                       required: bool = True) -> Optional[int]:
        """Record a file and the start of its history, returning its id.

        One call, and the routine writes both the manifest row and the baseline
        mutation. A file never exists without the record of where it was found.

        ``_call_rows``, because the binding is ``dataset_result`` and must stay
        so: ``control.p_file_manifest_ins`` hands back four values, and
        ``source_inventory`` reads ``o_manifest_created`` and
        ``o_inventory_created`` off the row to tell a new file from a new
        observation of one already known. A ``dataset_result`` binding leaves
        ``outputs`` empty and fills ``rows``, so ``_call`` -- which reads only
        ``outputs`` -- returned None here for every file, silently, against a
        signature and a docstring that both promise the id.
        """
        rows = self._call_rows("insert_file_manifest", {
            "path":            path,
            "file_name":       file_name,
            "base_name":       base_name,
            "file_extension":  file_extension,
            "checksum_sha256": checksum_sha256,
            "size_bytes":      size_bytes,
            "source_name":     source_name,
            "evidence":        evidence,
            "producer":        producer,
        }, required=required)
        # No rows is the unavailable-control answer that required=False allows,
        # and None is what this signature already promises for it.
        return rows[0].get("o_file_manifest_id") if rows else None

    def inventory_file_result(self, path: str, file_name: str, base_name: str,
                              file_extension: str, checksum_sha256: str,
                              size_bytes: int, source_name: Optional[str] = None,
                              evidence: Optional[dict[str, Any]] = None,
                              producer: Optional[dict[str, Any]] = None,
                              required: bool = True) -> Optional[dict[str, Any]]:
        """Record a file and the start of its history, returning the whole row.

        The same binding and the same single call as :meth:`inventory_file`,
        answering with everything ``control.p_file_manifest_ins`` returns --
        ``o_file_manifest_id``, ``o_manifest_created``, ``o_inventory_created``,
        ``o_batch_step_id`` -- because the inventory outcome is read off the two
        flags. ``inventory_file`` keeps answering with the id alone.
        """
        rows = self._call_rows("insert_file_manifest", {
            "path":            path,
            "file_name":       file_name,
            "base_name":       base_name,
            "file_extension":  file_extension,
            "checksum_sha256": checksum_sha256,
            "size_bytes":      size_bytes,
            "source_name":     source_name,
            "evidence":        evidence,
            "producer":        producer,
        }, required=required)
        # No rows is the unavailable-control answer that required=False allows.
        return dict(rows[0]) if rows else None

    def update_file_manifest(self, file_manifest_id: int,
                             required: bool = True, **fields: Any) -> None:
        """Change a file's current state. Absent fields are left alone."""
        values = {"file_manifest_id": file_manifest_id}
        for name in ("path", "file_name", "base_name", "file_extension",
                     "checksum_sha256", "size_bytes", "source_name",
                     "evidence", "producer", "data_profile_key"):
            values[name] = fields.get(name)
        self._call("update_file_manifest", values, required=required)

    def update_transform_query_sql(self, transform_query_id: int, query_sql: str,
                                   connection_name: Optional[str] = None,
                                   required: bool = True) -> None:
        """Save a working query as its transform's template, and its connection (#1334).

        The SQL is handed over exactly as given; the routine owns turning its
        reader's file argument into the template token. The connection is the
        Source's, written beside it; None where the Source names none.
        """
        self._call("update_transform_query_sql", {
            "transform_query_id": transform_query_id,
            "query_sql": query_sql,
            "connection_name": connection_name,
        }, required=required)

    def get_saved_query(self, saved_query_id: int) -> Optional[dict[str, Any]]:
        """Read one visible saved definition in this Control's installation.

        The owned procedure map runs on the signed-in configuration connection;
        the database decides inherited collection access from that session.
        """
        connection = connection_owner().configuration_connection(self._ctx)
        if connection is None:
            raise ConfigError("Saved SQL requires the signed-in owner's configuration connection.")
        rows = self._signed_in_rows(connection, "get_saved_query", {
            "saved_query_id": saved_query_id,
        })
        return dict(rows[0]) if rows else None

    def save_query(self, saved_query_id: Optional[int], name: str,
                   sql_statement: str, sql_dialect: str, *,
                   saved_query_collection_id: Optional[int] = None,
                   description: Optional[str] = None, plan: Optional[str] = None,
                   backlog_ids: Optional[list[int]] = None,
                   signed_in: bool = False, applied: Optional[bool] = None,
                   visibility: Optional[str] = None,
                   saved_query_collection_path: Optional[str] = None) -> dict[str, Any]:
        """Save a query through the control procedure map and return its stored row.

        Installation/run/batch inputs come from this Control's existing map
        context. The procedure derives ownership from the authenticated login;
        callers supply neither a login nor an execution connection.
        ``signed_in`` is retained for caller compatibility; no value permits
        substituting the service connection for the signed-in user's connection.
        ``visibility`` is the query's own (#2004): ``private`` or ``shared``; None
        keeps the stored value, and a new query is private unless stated shared.
        ``saved_query_collection_path`` (#1982) names the destination collection by its
        path (/owner/collection/...): the procedure uses it, or creates what is missing,
        in the same call; None keeps ``saved_query_collection_id`` or the current one.
        """
        if applied is not None and type(applied) is not bool:
            raise ConfigError("Saved SQL applied must be boolean or unknown.")
        if visibility is not None and visibility not in ("private", "shared"):
            raise ConfigError("Saved SQL visibility must be private or shared.")
        _logger.debug("control: save query id=%s", saved_query_id)
        values = {
            "saved_query_id": saved_query_id, "name": name,
            "sql_statement": sql_statement, "sql_dialect": sql_dialect,
            "saved_query_collection_id": saved_query_collection_id,
            "description": description, "plan": plan, "backlog_ids": backlog_ids, "applied": applied,
            "visibility": visibility,
            "saved_query_collection_path": saved_query_collection_path,
        }
        connection = connection_owner().configuration_connection(self._ctx)
        if connection is None:
            raise ConfigError("Saved SQL requires the signed-in owner's configuration connection.")
        saved = self._signed_in_stored(connection, "save_query", values, "saved_query_id")
        if isinstance(saved, str):
            saved = json.loads(saved)
        if (not isinstance(saved, Mapping) or not isinstance(saved.get("saved_query_id"), int)
                or saved["saved_query_id"] <= 0
                or saved.get("sql_statement") != sql_statement
                or saved.get("sql_dialect") != sql_dialect
                or saved_query_id is not None and saved["saved_query_id"] != saved_query_id):
            _logger.debug("control: saved-query procedure returned an invalid stored row id=%s",
                          saved_query_id)
            raise ConfigError("The saved-query procedure did not return its stored row.")
        if saved.get("applied") is not None and type(saved["applied"]) is not bool:
            raise ConfigError("The saved-query procedure returned invalid applied metadata.")
        for key, value in {"saved_query_collection_id": (saved_query_collection_id
                                                         if saved_query_collection_path is None
                                                         else None),
                           "description": description, "plan": plan, "applied": applied,
                           "visibility": visibility,
                           "backlog_ids": sorted(set(backlog_ids)) if backlog_ids is not None else None}.items():
            if value is not None and saved.get(key) != value:
                raise ConfigError(f"The saved-query procedure did not retain its stated {key}.")
        return dict(saved)

    def saved_query_collections(self) -> list[dict[str, Any]]:
        """The collections a saved query may be saved into here, each with its path (#1982).

        Read through the owned procedure map on the signed-in configuration connection,
        as ``get_saved_query`` is; the database applies the save's destination rule.
        """
        connection = connection_owner().configuration_connection(self._ctx)
        if connection is None:
            raise ConfigError("Saved SQL requires the signed-in owner's configuration connection.")
        return self._signed_in_rows(connection, "list_query_collections", {})

    def update_transform_columns(self, transform_id: int, columns: list[dict[str, Any]],
                                 required: bool = True) -> list[int]:
        """Save a transform's working column mapping; answer the saved ids in order.

        The entries are handed over exactly as given; the routine owns how they
        become rows -- updated, inserted, or kept as not exported.
        """
        saved = self._call("update_transform_columns", {
            "transform_id": transform_id,
            "columns": columns,
        }, required=required)
        if isinstance(saved, str):
            saved = json.loads(saved)
        return [int(one) for one in (saved or [])]

    def map_layout(self, map_kind: str, subject_identity: Mapping[str, Any],
                   screen_identity: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        """Read one exact saved map scope; a failed read is never an empty layout."""
        rows = self._call_rows("get_map_layout", {
            "map_kind": map_kind, "subject_identity": dict(subject_identity),
            "screen_identity": dict(screen_identity),
        }, required=True)
        if len(rows) > 1:
            raise ConfigError("The map layout read returned more than one saved scope.")
        return dict(rows[0]) if rows else None

    def save_map_layout(self, map_kind: str, subject_identity: Mapping[str, Any],
                        screen_identity: Mapping[str, Any], geometry: Mapping[str, Any],
                        expected_revision: int) -> None:
        """Persist the owner's complete geometry through its revision-checked routine."""
        self._call_rows("save_map_layout", {
            "map_kind": map_kind, "subject_identity": dict(subject_identity),
            "screen_identity": dict(screen_identity), "geometry": dict(geometry),
            "expected_revision": expected_revision,
        }, required=True)

    def object_map_claims(self) -> list[dict[str, Any]]:
        """ObjectMap's claims read (#1360): code.f_object_map_claims, in its order."""
        return [dict(row) for row in self._call_rows("get_object_map_claims", {}, required=True)]

    def object_map_relationships(self) -> list[dict[str, Any]]:
        """ObjectMap's relationships read (#1360): code.f_object_map_relationships, in its order."""
        return [dict(row) for row in self._call_rows("get_object_map_relationships", {},
                                                     required=True)]

    def object_map_placements(self) -> list[dict[str, Any]]:
        """ObjectMap's placements read (#1360): code.f_object_map_placements, in its order."""
        return [dict(row) for row in self._call_rows("get_object_map_placements", {},
                                                     required=True)]

    def object_map_areas(self) -> list[dict[str, Any]]:
        """ObjectMap's areas read (#1360): code.f_object_map_areas, in its order."""
        return [dict(row) for row in self._call_rows("get_object_map_areas", {}, required=True)]

    def object_map_area_links(self) -> list[dict[str, Any]]:
        """ObjectMap's area links read (#1360): code.f_object_map_area_links, in its order."""
        return [dict(row) for row in self._call_rows("get_object_map_area_links", {},
                                                     required=True)]

    def object_map_flows(self) -> list[dict[str, Any]]:
        """ObjectMap's flows read (#1360): code.f_object_map_flows, in its order."""
        return [dict(row) for row in self._call_rows("get_object_map_flows", {}, required=True)]

    def object_map_flow_commands(self) -> list[dict[str, Any]]:
        """ObjectMap's flow commands read (#1360): code.f_object_map_flow_commands."""
        return [dict(row) for row in self._call_rows("get_object_map_flow_commands", {},
                                                     required=True)]

    def object_map_flow_operations(self) -> list[dict[str, Any]]:
        """ObjectMap's flow operations read (#1360): code.f_object_map_flow_operations."""
        return [dict(row) for row in self._call_rows("get_object_map_flow_operations", {},
                                                     required=True)]

    def object_map_flow_requests(self) -> list[dict[str, Any]]:
        """ObjectMap's flow requests read (#1360): code.f_object_map_flow_requests."""
        return [dict(row) for row in self._call_rows("get_object_map_flow_requests", {},
                                                     required=True)]

    def object_map_flow_steps(self, symbol_id: int) -> list[dict[str, Any]]:
        """One symbol's flow steps (#1360): code.f_object_map_flow_steps, in its order."""
        return [dict(row) for row in self._call_rows("get_object_map_flow_steps", {
            "symbol_id": symbol_id,
        }, required=True)]

    def object_map_edge_evidence(self, sources: list[int],
                                 targets: list[int]) -> list[dict[str, Any]]:
        """The call sites supporting one mapped link (#1360): code.f_object_map_edge_evidence."""
        return [dict(row) for row in self._call_rows("get_object_map_edge_evidence", {
            "sources": list(sources), "targets": list(targets),
        }, required=True)]

    def object_map_structure_children(self, containers: list[str],
                                      include_tests: bool) -> list[dict[str, Any]]:
        """The immediate children of every listed structural container of the code index
        (#1773): code.f_object_map_structure_children -- '' is the estate."""
        return [dict(row) for row in self._call_rows("get_object_map_structure_children", {
            "containers": [str(one) for one in containers], "include_tests": bool(include_tests),
        }, required=True)]

    def object_map_structure_links(self, nodes: list[str], include_tests: bool,
                                   evidence: Optional[dict[str, str]] = None,
                                   ) -> list[dict[str, Any]]:
        """The resolved dependencies between the drawn structural objects (#1773), counted
        per (source, target, edge kind); with ``evidence`` naming one count, its
        relationships: code.f_object_map_structure_links."""
        return [dict(row) for row in self._call_rows("get_object_map_structure_links", {
            "nodes": [str(one) for one in nodes], "include_tests": bool(include_tests),
            "evidence": dict(evidence) if evidence else None,
        }, required=True)]

    def object_map_application(self, repository_key: Optional[str]) -> list[dict[str, Any]]:
        """The application built from one indexed repository (#1773 Phase 5), as descriptive
        rows -- its registration, operations, installations, workflows and AI tasks -- or,
        with no key, the applications whose recorded repository the current index does not
        hold: code.f_object_map_application."""
        return [dict(row) for row in self._call_rows("get_object_map_application", {
            "repository_key": None if repository_key is None else str(repository_key),
        }, required=True)]

    def object_map_structure_governance(self, nodes: list[str], include_tests: bool,
                                        evidence: Optional[str] = None) -> list[dict[str, Any]]:
        """The active canonical claims at the drawn structural objects (#1773 Phase 5), each at
        the most specific drawn object holding its owner, counted by outcome; with ``evidence``
        naming one object, its claims ('' the claims whose owner is not indexed):
        code.f_object_map_structure_governance."""
        return [dict(row) for row in self._call_rows("get_object_map_structure_governance", {
            "nodes": [str(one) for one in nodes], "include_tests": bool(include_tests),
            "evidence": evidence,
        }, required=True)]

    def object_map_table_context(self, catalog: str, provider: str, schema: str,
                                 table: Optional[str], node: Optional[str],
                                 installation: str, object_type: str = "table",
                                 signature: str = "",
                                 nodes: Optional[list[str]] = None) -> list[dict[str, Any]]:
        """An indexed object's neighbourhood (#1360): code.f_object_map_table_context.
        ``nodes`` (#1633): a set of indexed nodes, each a root, read at once -- the roots,
        their members and the lines between them; None reads the one root as before."""
        return [dict(row) for row in self._call_rows("get_object_map_table_context", {
            "catalog": catalog, "provider": provider, "schema": schema, "table": table,
            "node": node, "installation": installation,
            "object_type": object_type, "signature": signature,
            "nodes": None if nodes is None else [str(one) for one in nodes],
        }, required=True)]

    def object_map_column_lineage(self, catalog: str, provider: str,
                                  opened: list[tuple[str, str, str]],
                                  selected: Optional[int]) -> dict[str, Any]:
        """The derivations joining the opened tables' and views' columns (#1426).

        ``opened`` is (schema, name, object_type) per object open on the map;
        ``selected`` the index node of a selected member, or None. Answers
        ``columns``, ``transforms``, ``edges``, ``upstream`` and ``downstream``:
        code.f_object_map_column_lineage over #1425's graph. Reads only.
        """
        rows = self._call_rows("get_object_map_column_lineage", {
            "catalog": catalog, "provider": provider,
            "schemas": [one[0] for one in opened], "names": [one[1] for one in opened],
            "object_types": [one[2] for one in opened], "selected": selected,
        }, required=True)
        return dict(rows[0]) if rows else {
            "columns": [], "transforms": [], "edges": [], "upstream": [], "downstream": []}

    def object_map_column_focus(self, selected: int, depth: int | None) -> dict[str, Any]:
        """One column's lineage within ``depth`` graph edges, both ways (#1426); all
        of it where ``depth`` is None.

        code.f_object_map_column_focus: the members code.f_db_reachable reaches
        from ``selected`` over #1425's derivation edges at depth <= ``depth``
        (its own depth), or at any depth, and those edges with their evidence.
        Reads only.
        """
        rows = self._call_rows("get_object_map_column_focus", {
            "selected": selected, "depth": depth}, required=True)
        return dict(rows[0]) if rows else {"nodes": [], "edges": []}

    def database_object_reach(self, catalog: str, provider: str, schema: str, name: str,
                              object_type: str, signature: str,
                              limit: int | None) -> dict[str, Any] | None:
        """An indexed database object's full dependencies and dependents (#1429).

        code.f_database_object_reach: code.f_db_reachable over the object-level
        reference kinds, a member counting as its object. Answers ``object`` (with
        its reference analysis status), ``upstream`` (what it depends on) and
        ``downstream`` (what depends on it) -- each its total, deepest generation,
        how many objects are not completely analysed, whether it was truncated, and
        at most ``limit`` objects. None where the index holds no such object.
        Reads only.
        """
        rows = self._call_rows("get_database_object_reach", {
            "catalog": catalog, "provider": provider, "schema": schema, "name": name,
            "object_type": object_type, "signature": signature,
            "limit": limit,
        }, required=True)
        return dict(rows[0]) if rows else None

    def indexed_object_exists(self, schema: str, name: str, object_type: str,
                              signature: str) -> bool:
        """Whether the code index holds this database object (#541): code.f_indexed_object_exists."""
        return bool(self._call_rows("get_indexed_object", {
            "schema": schema, "name": name, "object_type": object_type, "signature": signature,
        }, required=True))

    def indexed_object_related(self, schema: str, name: str, object_type: str, signature: str,
                               reverse: bool) -> list[dict[str, Any]]:
        """One direction of an indexed object's edges (#541): code.f_indexed_object_related --
        what it depends on, or (``reverse``) what depends on it."""
        return [dict(row) for row in self._call_rows("get_indexed_object_related", {
            "schema": schema, "name": name, "object_type": object_type, "signature": signature,
            "reverse": reverse,
        }, required=True)]

    def indexed_object_reached_by_code(self, schema: str, name: str, object_type: str,
                                       signature: str) -> list[dict[str, Any]]:
        """Code reaching an indexed object through a procedure-map binding, one hop (#541):
        code.f_indexed_object_reached_by_code."""
        return [dict(row) for row in self._call_rows("get_indexed_object_reached_by_code", {
            "schema": schema, "name": name, "object_type": object_type, "signature": signature,
        }, required=True)]

    def index_object(self, code_symbol_id: int) -> dict[str, Any] | None:
        """One published code symbol with its owner, members and published relationships
        (#1485): code.f_index_object. None where the id names no published symbol."""
        rows = self._call_rows("get_index_object", {"code_symbol_id": code_symbol_id},
                               required=True)
        return dict(rows[0]) if rows else None

    def search_index_objects(self, text: str, limit: int) -> list[dict[str, Any]]:
        """Published symbols and active claims ranked against a description (#3090):
        code.f_index_object_search."""
        return [dict(row) for row in self._call_rows(
            "get_index_object_search", {"text": text, "limit": limit}, required=True)]

    def index_symbols_named(
            self,
            name: str,
            include_tests: bool,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_symbols_named (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_symbols_named", {
            "name": name,
            "include_tests": include_tests,
        }, required=True)]

    def index_symbols(
            self,
            code_symbol_ids: list[int],
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_symbols (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_symbols", {
            "code_symbol_ids": code_symbol_ids,
        }, required=True)]

    def index_files(
            self,
            repository_key: str | None,
            path: str,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_files (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_files", {
            "repository_key": repository_key,
            "path": path,
        }, required=True)]

    def index_database_objects(
            self,
            name: str,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_database_objects (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_database_objects", {
            "name": name,
        }, required=True)]

    def index_members(
            self,
            code_symbol_ids: list[int] | None,
            code_file_ids: list[int] | None,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_members (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_members", {
            "code_symbol_ids": code_symbol_ids,
            "code_file_ids": code_file_ids,
        }, required=True)]

    def index_class_attributes(
            self,
            code_symbol_id: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_class_attributes (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_class_attributes", {
            "code_symbol_id": code_symbol_id,
        }, required=True)]

    def index_parameters(
            self,
            code_symbol_id: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_parameters (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_parameters", {
            "code_symbol_id": code_symbol_id,
        }, required=True)]

    def index_return_sites(
            self,
            code_symbol_id: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_return_sites (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_return_sites", {
            "code_symbol_id": code_symbol_id,
        }, required=True)]

    def index_assignments(
            self,
            code_symbol_id: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_assignments (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_assignments", {
            "code_symbol_id": code_symbol_id,
        }, required=True)]

    def index_comments(
            self,
            code_file_id: int,
            start_line: int,
            end_line: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_comments (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_comments", {
            "code_file_id": code_file_id,
            "start_line": start_line,
            "end_line": end_line,
        }, required=True)]

    def index_definition_documentation(
            self,
            code_symbol_id: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_definition_documentation (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_definition_documentation", {
            "code_symbol_id": code_symbol_id,
        }, required=True)]

    def index_claim_history(
            self,
            code_symbol_id: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_claim_history (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_claim_history", {
            "code_symbol_id": code_symbol_id,
        }, required=True)]

    def index_approved_relationships(
            self,
            object_identity_ids: list[int],
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_approved_relationships (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_approved_relationships", {
            "object_identity_ids": object_identity_ids,
        }, required=True)]

    def index_relationships(
            self,
            code_symbol_ids: list[int] | None,
            code_file_ids: list[int] | None,
            possible_name: str | None,
            edge_kinds: list[str],
            incoming: bool,
            resolved: bool,
            include_tests: bool,
            limit: int | None,
            offset: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_relationships (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_relationships", {
            "code_symbol_ids": code_symbol_ids,
            "code_file_ids": code_file_ids,
            "possible_name": possible_name,
            "edge_kinds": edge_kinds,
            "incoming": incoming,
            "resolved": resolved,
            "include_tests": include_tests,
            "limit": limit,
            "offset": offset,
        }, required=True)]

    def index_relationship_object_counts(
            self,
            code_symbol_ids: list[int] | None,
            code_file_ids: list[int] | None,
            edge_kinds: list[str],
            incoming: bool,
            include_tests: bool,
            limit: int | None,
            offset: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_relationship_object_counts (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_relationship_object_counts", {
            "code_symbol_ids": code_symbol_ids,
            "code_file_ids": code_file_ids,
            "edge_kinds": edge_kinds,
            "incoming": incoming,
            "include_tests": include_tests,
            "limit": limit,
            "offset": offset,
        }, required=True)]

    def index_relationship_file_counts(
            self,
            code_symbol_ids: list[int] | None,
            code_file_ids: list[int] | None,
            possible_name: str | None,
            edge_kinds: list[str],
            incoming: bool,
            resolved: bool,
            include_tests: bool,
            by_directory: bool,
            limit: int | None,
            offset: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_relationship_file_counts (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_relationship_file_counts", {
            "code_symbol_ids": code_symbol_ids,
            "code_file_ids": code_file_ids,
            "possible_name": possible_name,
            "edge_kinds": edge_kinds,
            "incoming": incoming,
            "resolved": resolved,
            "include_tests": include_tests,
            "by_directory": by_directory,
            "limit": limit,
            "offset": offset,
        }, required=True)]

    def index_edge_details(
            self,
            code_edge_ids: list[int],
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_edge_details (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_edge_details", {
            "code_edge_ids": code_edge_ids,
        }, required=True)]

    def index_producer_relationships(
            self,
            code_symbol_id: int,
            incoming: bool,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_producer_relationships (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_producer_relationships", {
            "code_symbol_id": code_symbol_id,
            "incoming": incoming,
        }, required=True)]

    def index_database_members(
            self,
            code_db_object_id: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_database_members (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_database_members", {
            "code_db_object_id": code_db_object_id,
        }, required=True)]

    def index_database_references(
            self,
            code_db_object_id: int,
            code_db_member_id: int | None,
            incoming: bool,
            limit: int | None,
            offset: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_database_references (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_database_references", {
            "code_db_object_id": code_db_object_id,
            "code_db_member_id": code_db_member_id,
            "incoming": incoming,
            "limit": limit,
            "offset": offset,
        }, required=True)]

    def index_database_reference_counts(
            self,
            code_db_object_id: int,
            incoming: bool,
            limit: int | None,
            offset: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_database_reference_counts (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_database_reference_counts", {
            "code_db_object_id": code_db_object_id,
            "incoming": incoming,
            "limit": limit,
            "offset": offset,
        }, required=True)]

    def index_database_bindings(
            self,
            code_symbol_ids: list[int] | None,
            code_file_ids: list[int] | None,
            code_db_object_ids: list[int] | None,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_database_bindings (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_database_bindings", {
            "code_symbol_ids": code_symbol_ids,
            "code_file_ids": code_file_ids,
            "code_db_object_ids": code_db_object_ids,
        }, required=True)]

    def index_attribute_references(
            self,
            code_class_attribute_id: int,
    ) -> list[dict[str, Any]]:
        """Rows of code.f_index_attribute_references (#3200), unchanged."""
        return [dict(row) for row in self._call_rows("get_index_attribute_references", {
            "code_class_attribute_id": code_class_attribute_id,
        }, required=True)]

    def published_repository(self, repository_key: str) -> dict[str, Any] | None:
        """One published repository's facts by repository_key (#1990):
        code.f_published_repository. None where the key was never published. A read
        only: what the facts mean is the reader's."""
        rows = self._call_rows("get_published_repository", {"repository_key": repository_key},
                               required=True)
        return dict(rows[0]) if rows else None

    def update_workflow(self, workflow_id: int, definition: dict[str, Any],
                        required: bool = True) -> dict[str, list[int]]:
        """Save a Workflow's complete definition; answer the saved ids in order (#1325).

        The definition is handed over exactly as given; the routine owns how it
        becomes rows -- updated by id, inserted without one, deleted when not sent.
        Answers ``{"processes": [...], "steps": [...], "groups": [...]}``, each in saved
        order (groups depth first, #2132).
        """
        saved = self._call("update_workflow", {
            "workflow_id": int(workflow_id),
            "definition": definition,
        }, required=required)
        if isinstance(saved, str):
            saved = json.loads(saved)
        saved = dict(saved or {})
        return {part: [int(one) for one in (saved.get(part) or [])]
                for part in ("processes", "steps", "groups")}

    def save_transform_target(self, transform_id: int, transform_target_id: Optional[int],
                              declaration: Mapping[str, Any], required: bool = True) -> int:
        """Save one of a Transform's Targets exactly as it holds it; answer its saved id (#1334).

        ``declaration`` is the Target's own declarative form, handed over unchanged:
        the routine writes every value it states and nothing more. With no
        ``transform_target_id`` a new saved Target is made; with one, it is updated.
        """
        saved = self._call("save_transform_target", {
            "transform_id": transform_id,
            "transform_target_id": transform_target_id,
            "declaration": dict(declaration),
        }, required=required)
        return int(saved)

    def transform_targets(self, transform_id: int,
                          required: bool = True) -> list[dict[str, Any]]:
        """A Transform's saved Targets, default first, each with its declaration (#1334).

        Rows of control.transform_target_vw: the saved identity, the name, whether it
        is the default, and ``declaration`` -- what the Target is rebuilt from.
        """
        return [
            dict(row) for row in (self._call_rows("list_transform_targets", {
                "transform_id": transform_id,
            }, required=required) or [])
        ]

    def ai_configuration(self, installation: str,
                         required: bool = True) -> list[dict[str, Any]]:
        """One installation's AI configuration: ai.ai_installation_vw, one row per task (#1296).

        Each row carries the installation's stated defaults, the task's stated
        values, the effective values, the task's tools and the installation's
        available engines. The view owns the inheritance; nothing here re-derives it.
        """
        return [
            dict(row) for row in (self._call_rows("get_ai_configuration", {
                "installation": str(installation),
            }, required=required) or [])
        ]

    def references(self, application: str, operation: str,
                   required: bool = True) -> list[dict[str, Any]]:
        """One operation's setting references (#1330): code.reference_vw rows.

        The detailed instructions for each setting the operation exposes to a
        workflow -- ``setting_path`` (list positions removed), ``title``,
        ``instructions`` (Markdown) and ``example``. Required by default, as the
        Workflow's own read (``workflow``) is: an optional read answers nothing
        whenever ``control.enabled`` is off, which would hide every reference
        without a word.
        """
        return [
            dict(row) for row in (self._call_rows("get_reference", {
                "application": str(application),
                "operation": str(operation),
            }, required=required) or [])
        ]

    def http_operation(self, installation: str, adapter_key: Optional[str] = None,
                       required: bool = True) -> list[dict[str, Any]]:
        """One installation's HTTP operations, execution-ready (backlog 813).

        Each row is one operation as control.http_operation_vw shapes it: the
        operation and its settings in typed columns. The view owns that
        assembly; nothing here re-derives it. ``adapter_key`` None answers
        every operation of the installation.
        """
        return [
            dict(row) for row in (self._call_rows("get_http_operation", {
                "installation": str(installation),
                "adapter_key": None if adapter_key is None else str(adapter_key),
            }, required=required) or [])
        ]

    def workflow(self, installation: str, workflow_name: Optional[str] = None,
                 required: bool = True) -> list[dict[str, Any]]:
        """One installation's workflow definitions, one row per step (backlog 963).

        Each row is one workflow step as control.workflow_flat_vw shapes it, in
        execution order. The view owns that assembly; nothing here re-derives
        it. ``workflow_name`` None answers every workflow of the installation.
        """
        return [
            dict(row) for row in (self._call_rows("get_workflow", {
                "installation": str(installation),
                "workflow_name": None if workflow_name is None else str(workflow_name),
            }, required=required) or [])
        ]

    def workflow_definition(self, installation: str, *, workflow_name: Optional[str] = None,
                            workflow_id: Any = None, workflow_process_id: Any = None,
                            workflow_step_id: Any = None,
                            required: bool = True) -> list[dict[str, Any]]:
        """One installation's Workflow definitions, each as the Workflow states it (#2209).

        Rows of control.workflow_definition_vw: ``workflow_id``, ``workflow_name`` and
        ``definition`` -- nested exactly as :meth:`update_workflow` takes it. Named by
        its name, its id, or the id of one of its processes or steps; none answers every
        workflow. The view owns that assembly; nothing here re-derives it.
        """
        def given(value: Any) -> Optional[int]:
            """An id as the routine takes it; None where none is named."""
            return None if value is None else int(value)

        rows = self._call_rows("get_workflow_definition", {
            "installation": str(installation),
            "workflow_name": None if workflow_name is None else str(workflow_name),
            "workflow_id": given(workflow_id),
            "workflow_process_id": given(workflow_process_id),
            "workflow_step_id": given(workflow_step_id),
        }, required=required) or []
        return [{**dict(row), "definition": json.loads(row["definition"])
                 if isinstance(row.get("definition"), str) else row.get("definition")}
                for row in rows]

    def ai_engine_profiles(self, installation: str,
                           required: bool = True) -> list[dict[str, Any]]:
        """The engine profiles available to one installation (#1296).

        ai.ai_installation_vw carries them on every row as ``engines`` -- the
        installation's ai_installation_engine rows, each as ai.ai_engine_profile
        holds it -- so they are read with the configuration, once. The profile's
        own is_enabled travels with the row and remains a further restriction.
        """
        rows = self.ai_configuration(installation, required=required)
        return [dict(row) for row in (rows[0].get("engines") or [])] if rows else []

    def ai_instructions(self, required: bool = True) -> list[dict[str, Any]]:
        """Every instruction the estate offers, with its contract body."""
        return [
            dict(row) for row in
            (self._call_rows("get_ai_instruction", {}, required=required) or [])
        ]

    def update_ai_installation_defaults(self, installation: str,
                                        changes: Mapping[str, Any]) -> None:
        """Save the edited default AI settings of one installation (#1191, #1296, #1763).

        ``changes`` is the change set, handed over exactly as given; the routine
        owns what each key means and how it becomes the installation's row.
        Administration runs as the signed-in user, on the installation's signed-in
        configuration connection, as ``save_query(signed_in=True)`` does.
        """
        self._signed_in_call(self._signed_in_configuration_connection(),
                             "update_ai_installation_defaults", {
                                 "installation": str(installation),
                                 "changes": dict(changes),
                             })

    def update_ai_installation_task(self, installation: str, task_key: str,
                                    changes: Mapping[str, Any]) -> None:
        """Save the edited AI settings of one installation task (#1191, #1296, #1763).

        ``changes`` is the change set, handed over exactly as given; the routine
        owns what each key means and how it becomes the installation task's row.
        Administration runs as the signed-in user, on the installation's signed-in
        configuration connection, as ``save_query(signed_in=True)`` does.
        """
        self._signed_in_call(self._signed_in_configuration_connection(),
                             "update_ai_installation_task", {
                                 "installation": str(installation),
                                 "task_key": str(task_key),
                                 "changes": dict(changes),
                             })

    def _signed_in_configuration_connection(self) -> Any:
        """The installation's signed-in configuration connection, or a refusal.

        Resolved by ConnectionOwner, exactly as ``save_query(signed_in=True)``
        resolves it; there is no fallback to this Control's own connection.

        Raises:
            ConfigError: When this runtime has no signed-in configuration connection.
        """
        connection = connection_owner().configuration_connection(self._ctx)
        if connection is None:
            raise ConfigError("AI settings administration requires the signed-in "
                              "user's configuration connection.")
        return connection

    # -- AI conversations (backlog 1338) --------------------------------------

    def create_ai_conversation(self, installation_id: int, application_id: int,
                               subject_identity: dict[str, Any], *,
                               title: Optional[str] = None,
                               owner_user_id: Optional[int] = None,
                               required: bool = True) -> Optional[int]:
        """Begin one AI conversation about one subject; return its id.

        The routine owns the row: it begins active and empty, owned by
        ``owner_user_id`` (config.user, #2045), or by no one where none is given.
        """
        return self._call("insert_ai_conversation", {
            "installation_id": int(installation_id),
            "application_id": int(application_id),
            "subject_identity": dict(subject_identity),
            "title": title,
            "owner_user_id": None if owner_user_id is None else int(owner_user_id),
        }, required=required)

    def append_ai_conversation_message(self, conversation_id: int, *, run_id: Optional[int],
                                       role: str, content: str,
                                       profile_key: Optional[str] = None,
                                       task_key: Optional[str] = None,
                                       engine_key: Optional[str] = None,
                                       model_identifier: Optional[str] = None,
                                       author_user_id: Optional[int] = None,
                                       require_tree_visibility: bool = False,
                                       exchange: bool = False,
                                       answer_content: Optional[str] = None,
                                       answer_profile_key: Optional[str] = None,
                                       answer_task_key: Optional[str] = None,
                                       answer_engine_key: Optional[str] = None,
                                       answer_model_identifier: Optional[str] = None,
                                       required: bool = True) -> Optional[int]:
        """Append one message to an active AI conversation; return its id.

        With ``exchange`` the prompt and its answer (``answer_content`` when given) are
        recorded by the one call, so no other recording can fall between them (#3031). The
        routine compares an exchange already recorded for the run: an identical one is not
        recorded again and the id is None; a different one is refused. A binding that does
        not map the exchange inputs is a ConfigError, never a silently dropped answer.

        Its order is the routine's: the conversation's next sequence. An assistant
        message names the engine profile and task that gave it (#1725). The routine
        records their identities with the engine and model; an engine or model not
        given is taken from the profile, and a key that does not resolve stays
        unknown (#2439).
        A human contribution names its signed-in author when established. A
        non-owner appends on the signed-in connection with Tree access enforced.
        """
        values = {
            "conversation_id": int(conversation_id),
            "run_id": run_id,
            "role": str(role),
            "content": str(content),
            "profile_key": profile_key,
            "task_key": task_key,
            "engine_key": engine_key,
            "model_identifier": model_identifier,
            "author_user_id": author_user_id,
            "require_tree_visibility": require_tree_visibility,
            "exchange": bool(exchange),
            "answer_content": answer_content,
            "answer_profile_key": answer_profile_key,
            "answer_task_key": answer_task_key,
            "answer_engine_key": answer_engine_key,
            "answer_model_identifier": answer_model_identifier,
        }
        if not require_tree_visibility:
            if exchange or answer_content is not None:
                self._require_exchange_binding(self._action_handle(
                    "insert_ai_conversation_message", required))
            return self._call("insert_ai_conversation_message", values, required=required)
        connection = connection_owner().configuration_connection(self._ctx)
        if connection is None:
            raise ConfigError("Contributing to a shared conversation requires a signed-in connection.")
        if exchange or answer_content is not None:
            self._require_exchange_binding(connection.handle())
        result = self._signed_in_call(connection, "insert_ai_conversation_message", values)
        return next(iter((result.get("outputs") or {}).values()), None)

    def _require_exchange_binding(self, handle: Any) -> None:
        """Refuse an exchange when the message binding does not map its inputs (#3031).

        An older map would otherwise record the prompt alone and drop the answer without
        a sign. With no handle there is nothing to resolve, and the call itself decides.
        """
        if handle is None:
            return
        inputs = self._procedure("insert_ai_conversation_message", handle).inputs
        missing = sorted(_EXCHANGE_INPUTS - set(inputs))
        if missing:
            raise ConfigError(
                "The insert_ai_conversation_message binding does not map "
                f"{', '.join(missing)}; install the map that records an exchange in one call."
            )

    def update_ai_conversation_status(self, conversation_id: int, status: str,
                                      required: bool = True) -> None:
        """Archive a conversation or reopen it using the signed-in connection."""
        values = {
            "conversation_id": int(conversation_id),
            "status": str(status),
        }
        if status == "active":
            connection = self._signed_in_configuration_connection()
            self._signed_in_call(connection, "update_ai_conversation_status", values)
        else:
            self._call("update_ai_conversation_status", values, required=required)

    def ai_conversations(self, *, conversation_id: Optional[int] = None,
                         installation_id: Optional[int] = None,
                         application_id: Optional[int] = None,
                         subject_identity: Optional[dict[str, Any]] = None,
                         status: Optional[str] = None,
                         required: bool = True) -> list[dict[str, Any]]:
        """AI conversations by id, or by installation, application and subject.

        Most recently updated first, as the routine orders them; ``status``
        narrows either.
        """
        return [
            dict(row) for row in (self._call_rows("get_ai_conversation", {
                "conversation_id": conversation_id,
                "installation_id": installation_id,
                "application_id": application_id,
                "subject_identity": None if subject_identity is None else dict(subject_identity),
                "status": status,
            }, required=required) or [])
        ]

    def ai_conversation_messages(self, conversation_id: int,
                                 required: bool = True, *,
                                 require_tree_visibility: bool = False) -> list[dict[str, Any]]:
        """One AI conversation's messages in order, with run status and known authors."""
        values = {"conversation_id": int(conversation_id),
                  "require_tree_visibility": require_tree_visibility}
        if require_tree_visibility:
            connection = connection_owner().configuration_connection(self._ctx)
            if connection is None:
                raise ConfigError("Reading a shared conversation requires a signed-in connection.")
            return self._signed_in_rows(connection, "get_ai_conversation_messages", values)
        return [
            dict(row) for row in (self._call_rows("get_ai_conversation_messages", values,
                                                 required=required) or [])
        ]

    def ai_conversation_list(self, installation_id: int, owner_user_id: int, *,
                             status: Optional[str] = None,
                             required: bool = True) -> list[dict[str, Any]]:
        """The conversations one config.user owns in an installation (#2058).

        Newest first, each with its first user prompt in full, as
        ``ai.f_ai_conversation_list`` answers them; ``status`` narrows to one. Only
        that owner's: an unowned conversation is never answered.
        """
        return [
            dict(row) for row in (self._call_rows("get_ai_conversation_list", {
                "installation_id": int(installation_id),
                "owner_user_id": int(owner_user_id),
                "status": status,
            }, required=required) or [])
        ]

    def add_ai_conversation_segments(self, conversation_id: int,
                                     segments: list[dict[str, Any]],
                                     required: bool = True) -> Optional[int]:
        """Establish segments of one AI conversation (#2087); how many were added.

        Each segment is a range of whole exchanges ({first_sequence, last_sequence}); a
        range already stored adds nothing; one overlapping a stored range is refused by
        the routine -- established boundaries never change.
        """
        return self._call("insert_ai_conversation_segments", {
            "conversation_id": int(conversation_id),
            "segments": {"segments": [{"first_sequence": int(one["first_sequence"]),
                                       "last_sequence": int(one["last_sequence"])}
                                      for one in segments]},
        }, required=required)

    def set_ai_conversation_condensation(self, segment_id: int, content: str, run_id: int,
                                         execution_id: str,
                                         required: bool = True) -> Optional[bool]:
        """Store one segment's condensation, whole, once (#2087); whether it was stored.

        ``run_id`` is the run it served, ``execution_id`` the execution that produced it
        (#2107). A segment that already has a condensation keeps it.
        """
        return self._call("set_ai_conversation_condensation", {
            "segment_id": int(segment_id),
            "content": str(content),
            "run_id": int(run_id),
            "execution_id": str(execution_id),
        }, required=required)

    def ai_conversation_segments(self, conversation_id: int,
                                 required: bool = True) -> list[dict[str, Any]]:
        """One AI conversation's segments, oldest first, with their condensations (#2087)."""
        return [
            dict(row) for row in (self._call_rows("get_ai_conversation_segments", {
                "conversation_id": int(conversation_id),
            }, required=required) or [])
        ]

    def ai_experiences(self, installation_id: int, application_id: int,
                       subject_identity: dict[str, Any],
                       required: bool = True) -> list[dict[str, Any]]:
        """One subject's existing AI experience, every generation (#1344).

        control.f_ai_experience_get, for reconciliation and recall alike: each
        experience with its ``validation_state``, ``is_superseded``, ``staleness``,
        ``is_authoritative``, ``verified_claims`` and ``evidence``. The routine owns
        the scope -- this installation, application and subject only -- and matches the
        identity exactly, so a subject written with an empty catalog and with the
        database its configured connection reaches (one subject, #3146) is read under
        both forms. Each row names the form it is filed under (``subject_identity``): a
        new experience of the subject is filed under that lineage, never a second one.
        A connection that is not configured, or names no database, has no equivalent
        form: only the identity as given is read.
        """
        from rey_lib.ai.experience.verification import equivalent_identities
        from rey_lib.db.connection import shared_connection
        from rey_lib.errors.error_utils import ConfigError

        identity = dict(subject_identity)
        forms: tuple[dict[str, Any], ...] = (identity,)
        name = str(identity.get("connection") or "")
        if name and "catalog" in identity:
            try:
                forms = equivalent_identities(identity, shared_connection(self._ctx, name))
            except ConfigError:
                forms = (identity,)
        rows: dict[int, dict[str, Any]] = {}
        for form in forms:
            for row in (self._call_rows("get_ai_experience", {
                "installation_id": int(installation_id),
                "application_id": int(application_id),
                "subject_identity": dict(form),
            }, required=required) or []):
                rows.setdefault(int(row["ai_experience_id"]),
                                {**dict(row), "subject_identity": dict(form)})
        return list(rows.values())

    def sql_executions(self, installation_id: int, connection_name: str, schema: str,
                       name: str, required: bool = True) -> list[dict[str, Any]]:
        """One database object's past Data Workbench executions, newest first (#1344).

        control.f_sql_execution_get: the SQL_EXECUTION records rey_db_admin wrote for
        the object's connection, schema and name in this installation -- each
        ``run_log_id``, ``status``, ``recorded_ts`` and ``duration_ms``, and nothing
        else. The routine owns the selection; no SQL, error text or payload is read.
        """
        return [
            dict(row) for row in (self._call_rows("get_sql_executions", {
                "installation_id": int(installation_id),
                "connection_name": str(connection_name),
                "schema": str(schema),
                "name": str(name),
            }, required=required) or [])
        ]

    def experience_indexed_object(self, schema: str, name: str,
                                  required: bool = True) -> list[dict[str, Any]]:
        """One database object as the database index holds it (#1344, #1360).

        code.f_experience_indexed_object: every indexed object of that schema and
        name, in every source -- ``code_db_object_id``, ``source_key`` -- with each
        ``member_name`` (None when it has none). The experience verifier decides
        from these rows; nothing here resolves them.
        """
        return [
            dict(row) for row in (self._call_rows("get_experience_indexed_object", {
                "schema": str(schema),
                "name": str(name),
            }, required=required) or [])
        ]

    def analysis_contract(self, name: str) -> Optional[dict[str, Any]]:
        """This installation's stored analysis contract ``name``, or None.

        Read on demand (backlog 903): ``name``, ``format`` and the complete
        ``contract_text``. The installation is not passed -- the binding reads
        it off :attr:`installation_id`. Always required: a caller asks only
        when it names a contract, so a missing binding is a configuration
        fault, refused by the procedure map. Parsing is rey_lib.analysis'.
        """
        rows = self._call_rows("get_analysis_contract", {
            "name": str(name),
        }, required=True) or []
        return dict(rows[0]) if rows else None

    def get_datafile_registry(self, datafile_type: str, file_path: str,
                              required: bool = True) -> Optional[dict[str, Any]]:
        """This installation's governed defaults for a DataFile type, or None.

        The one runtime read of the DataFile registry (backlog #1159):
        ``datafile_type``, ``default_sql`` -- its ``{file_path}`` already
        resolved to ``file_path`` by the routine -- and ``connection_name``.
        None is the answer "this type has no default". The installation is not
        passed: the binding reads it off :attr:`installation_id`. The type is
        the one the DataFile states; nothing here classifies a file.
        """
        rows = self._call_rows("get_datafile_registry", {
            "datafile_type": str(datafile_type),
            "file_path": str(file_path),
        }, required=required) or []
        return dict(rows[0]) if rows else None

    def get_application_installations(self, installation_id: int,
                                      application: str | None = None) -> list[dict[str, Any]]:
        """Read installation/application declarations without interpreting settings (#1297).

        Each independent application owns the settings it consumes. Control
        carries the governed rows; it does not merge them into ctx, resolve
        paths, supply defaults, or construct application/domain objects.
        """
        return [
            dict(row) for row in (self._call_rows("get_application_installations", {
                "installation_id": installation_id,
                "application": application,
            }, required=True) or [])
        ]

    def get_application_capabilities(self, application: str,
                                     required: bool = True) -> list[dict[str, Any]]:
        """The canonical-object capabilities one application declares, as governed (#1196 D1).

        The governed read boundary and nothing more: ``application`` is the
        application's own name; each row is one enabled declaration as
        code.application_capability holds it -- ``capability_key``,
        ``description``, ``target_kinds``, ``input_contract`` and ``access`` --
        carried unread. Estate-wide like the application it belongs to, so no
        installation is passed. Nothing here dispatches a capability, resolves
        an executable, or judges whether a capability applies: the owner's
        invocation does, against its registration and its approved catalogue.
        """
        return [
            dict(row) for row in (self._call_rows("get_application_capabilities", {
                "application": str(application),
            }, required=required) or [])
        ]

    def subject_panel(self, subject_key: str,
                      required: bool = True) -> Optional[dict[str, Any]]:
        """The governed presentation one resolved subject declares, or None (backlog 1215).

        The governed read boundary and nothing more: ``subject_key`` is the
        subject as already resolved (e.g. ``file.yaml``); the row is its
        tree.subject_panel declaration -- ``panel`` and ``panel_settings`` --
        carried unread. None is the answer "nothing is declared for this
        subject", never a default. Estate-wide, so no installation is passed.
        Nothing here resolves a subject, chooses a panel or knows a subject
        family: Projection.for_subject is the only reader.
        """
        rows = self._call_rows("get_subject_panel", {
            "subject_key": str(subject_key),
        }, required=required) or []
        return dict(rows[0]) if rows else None

    def tree_tabs(self, connection: Any, installation: str,
                  placement: str) -> list[dict[str, Any]]:
        """The governed Tree groups ``installation`` surfaces in ``placement`` (#1218, #1360).

        tree.f_tree_tabs: each group's ``tree_group_id``, ``tree_group_key``,
        ``label``, ``icon``, ``panel_key`` and ``panel_configuration``, in the
        routine's display order. Which groups, and their order, are the
        routine's answer; nothing here decides them. composition.tree_groups is
        the only reader.

        Read on ``connection``, the signed-in user's own tree connection (#1617):
        PostgreSQL answers with that user's permissions, never this Control's.
        """
        return self._signed_in_rows(connection, "get_tree_tabs", {
            "installation": str(installation),
            "placement": str(placement),
        })

    def tree_rows(self, connection: Any, expansion_tvw: Optional[str],
                  row_type: Optional[str], tree_group_id: Optional[int],
                  tree_root_id: Optional[int], parent_node_key: Optional[str],
                  row_limit: Optional[int]) -> list[dict[str, Any]]:
        """The Tree rows one expansion owns, in the Tree's presentation order (#1207, #1360).

        tree.f_tree_rows_ordered: tree.f_tree_rows, unchanged, ordered and
        bounded. Which provider answers, every filter and every refusal are the
        database's; a None filter binds as NULL and applies no predicate, and a
        None ``row_limit`` is no limit. The rows are carried as the routine
        emitted them. TreeDataObject.rows is the only reader.

        Read on ``connection``, the signed-in user's own tree connection (#1617):
        PostgreSQL answers with that user's permissions, never this Control's.
        """
        return self._signed_in_rows(connection, "get_tree_rows", {
            "expansion_tvw": expansion_tvw,
            "row_type": row_type,
            "tree_group_id": tree_group_id,
            "tree_root_id": tree_root_id,
            "parent_node_key": parent_node_key,
            "row_limit": row_limit,
        })

    # -- Rey users and user-managed connections (config.user_and_connection_domain_objects)
    #
    # The governed reads and writes of the five config tables: config.f_* return the
    # rows of config.user_vw / config.connection_vw; config.p_* return the stored row
    # as jsonb. Each runs on the signed-in user's own connection, handed in, never on
    # this Control's system connection: the database derives the requesting Rey user
    # from that session's authenticated identity and authorizes it by its grants. The
    # one exception is config_connection_list, the bootstrap read (#1605), which runs
    # on this Control's own connection and carries no user. This
    # Control's map names the routines. User (rey_lib.config.user) and Connection
    # (rey_lib.db.connection) are the only readers; nothing here decides what a row means.

    def binds(self, action_name: str) -> bool:
        """Whether this Control's procedure map declares ``action_name``.

        An installation carries a binding only where it has a caller (rule
        an_installation_gets_only_the_capabilities_it_uses); an optional reader
        asks first rather than calling a binding its map does not declare.
        """
        try:
            resolve_routine_binding(self._map, self._map_name, str(action_name))
        except ConfigError:
            return False
        return True

    def _signed_in_call(self, connection: Any, action_name: str,
                        variables: dict[str, Any]) -> dict[str, Any]:
        """Execute one mapped config routine on the signed-in user's ``connection``.

        Raises:
            ConfigError: When the routine is not mapped or the connection cannot open.
            DatabaseError: When the database refuses or fails the routine.
        """
        handle = connection.handle()
        return self._procedure(action_name, handle).call(
            handle, variables, self.run_log, run_ctx=self,
        )

    def _signed_in_rows(self, connection: Any, action_name: str,
                        variables: dict[str, Any]) -> list[dict[str, Any]]:
        """The rows a mapped config read answers on the signed-in user's ``connection``."""
        result = self._signed_in_call(connection, action_name, variables)
        return [dict(row) for row in (result.get("rows") or [])]

    def _signed_in_stored(self, connection: Any, action_name: str,
                          variables: dict[str, Any], key: str) -> dict[str, Any]:
        """The stored row a mapped config procedure answers on ``connection``."""
        outputs = self._signed_in_call(connection, action_name, variables).get("outputs") or {}
        return _stored_row(next(iter(outputs.values()), None), key, action_name)

    def user_row(self, connection: Any, user_id: int) -> Optional[dict[str, Any]]:
        """config.f_user_get: the user ``user_id``, or None."""
        rows = self._signed_in_rows(connection, "get_user", {"user_id": int(user_id)})
        return rows[0] if rows else None

    def user_rows(self, connection: Any) -> list[dict[str, Any]]:
        """config.f_user_list: every Rey user, by username."""
        return self._signed_in_rows(connection, "list_users", {})

    def connection_owner_for_identity(self, issuer: str, subject: str) -> Optional[dict[str, Any]]:
        """Find the Rey user for the canonical resolver's validated identity."""
        return self.user_row_for_identity(self.connection, issuer, subject)

    def user_row_for_identity(self, connection: Any, identity_provider: str,
                              external_user_id: str) -> Optional[dict[str, Any]]:
        """config.f_user_find: the user an external identity belongs to, or None."""
        rows = self._signed_in_rows(connection, "find_user", {
            "identity_provider": str(identity_provider),
            "external_user_id": str(external_user_id),
        })
        return rows[0] if rows else None

    def create_user(self, connection: Any, username: str, display_name: Optional[str],
                    email: Optional[str], identity_provider: str,
                    external_user_id: str) -> dict[str, Any]:
        """config.p_user_ins: a user with its first external identity; its stored row."""
        return self._signed_in_stored(connection, "create_user", {
            "username": username, "display_name": display_name, "email": email,
            "identity_provider": identity_provider, "external_user_id": external_user_id,
        }, "user_id")

    def add_user_identity(self, connection: Any, user_id: int, identity_provider: str,
                          external_user_id: str) -> dict[str, Any]:
        """config.p_user_identity_ins: another external identity; the user's stored row."""
        return self._signed_in_stored(connection, "add_user_identity", {
            "user_id": int(user_id), "identity_provider": identity_provider,
            "external_user_id": external_user_id,
        }, "user_id")

    def remove_user_identity(self, connection: Any, user_id: int,
                             user_identity_id: int) -> dict[str, Any]:
        """config.p_user_identity_del: one external identity removed; the user's stored row."""
        return self._signed_in_stored(connection, "remove_user_identity", {
            "user_id": int(user_id), "user_identity_id": int(user_identity_id),
        }, "user_id")

    def update_user_settings(self, connection: Any, user_id: int,
                             settings: Mapping[str, Any]) -> dict[str, Any]:
        """config.p_user_settings_upd: ``settings`` merged in; the user's stored row."""
        return self._signed_in_stored(connection, "update_user_settings", {
            "user_id": int(user_id), "settings": dict(settings),
        }, "user_id")

    def update_user(self, connection: Any, user_id: int, username: str,
                    display_name: Optional[str], email: Optional[str], is_active: bool,
                    settings: Mapping[str, Any]) -> dict[str, Any]:
        """config.p_user_upd: the user's record and whole settings, saved as sent; its stored row."""
        return self._signed_in_stored(connection, "update_user", {
            "user_id": int(user_id), "username": username, "display_name": display_name,
            "email": email, "is_active": bool(is_active), "settings": dict(settings),
        }, "user_id")

    def config_connection_rows(self, connection: Any) -> list[dict[str, Any]]:
        """config.p_connection_get on the signed-in user's ``connection`` (#1617).

        The installation's available connections, as the procedure answers them. The
        installation is this Control's (``installation_id``, bound by the map).
        """
        outputs = self._signed_in_call(connection, "get_config_connections", {}).get(
            "outputs") or {}
        return _connection_rows(next(iter(outputs.values()), None))

    def config_connection_list(self) -> list[dict[str, Any]]:
        """config.p_connection_get on this Control's own connection (#1605, #1617).

        The startup read, before anyone signs in, as the control login, whose bootstrap
        role grants the read. It says nothing about who may use a row; ConnectionOwner
        applies the startup rule. The installation is this Control's
        (``installation_id``, bound by the map).
        """
        return _connection_rows(self._call("get_config_connections", {}, required=True))

    def save_config_connection(self, connection: Any,
                               values: Mapping[str, Any]) -> dict[str, Any]:
        """config.p_connection_save: a new or existing connection saved (#1617); its stored row.

        ``connection_id`` None makes a connection the signed-in user owns; otherwise the
        database refuses anyone but its owner.
        """
        return self._signed_in_stored(connection, "save_config_connection", dict(values),
                                      "connection_id")

    def delete_config_connection(self, connection: Any, connection_id: int) -> dict[str, Any]:
        """config.p_connection_del: the owner's deletion; the deleted connection's row."""
        return self._signed_in_stored(connection, "delete_config_connection", {
            "connection_id": int(connection_id),
        }, "connection_id")

    def data_profile_for_key(self, data_profile_key: str,
                             required: bool = True) -> Optional[int]:
        """The profile this group already has, or None.

        None means the group has not been profiled. A group is profiled once and
        never again, so this is what decides whether the work is done rather
        than something re-derived from the files in it -- and the id it answers
        with is what a file's manifest is stamped with.
        """
        rows = self._call_rows("get_data_profile", {
            "data_profile_key": str(data_profile_key),
        }, required=required) or []
        for row in rows:
            return int(dict(row)["data_profile_id"])
        return None

    def enrich_data_profile(self, data_profile_id: int,
                            source_hash: Optional[str] = None,
                            profile_schema_version: Optional[int] = None,
                            profile_method: Optional[str] = None,
                            profile_method_version: Optional[str] = None,
                            row_count: Optional[int] = None,
                            size_bytes: Optional[int] = None,
                            distribution: Optional[dict[str, Any]] = None,
                            required: bool = True) -> None:
        """Fill in what a profile is missing, without overwriting what it has.

        NOTHING CALLS THIS. It exists for a profile that was resolved without
        its attributes and needs completing afterwards.
        :meth:`insert_data_profile` writes the whole row in one call, so the
        profiling path has nothing left for this to fill.

        Every column is filled through COALESCE, so a value already stored is
        kept. A matched profile matched on its natural key, so what is there
        came from a real earlier reading of a file with that layout; replacing
        it would churn the row on every run and make the stored value mean "the
        last file profiled" rather than "what this structure was measured as".

        The identity columns -- installation_id, row_count, data_profile_key
        and header_definition -- are not arguments. They are what the profile
        was matched on, and assigning one would move the profile out from under
        anything referencing it.

        Args:
            data_profile_id: The profile to complete.
            source_hash: Digest of the representation that was read.
            profile_schema_version: Version of the profile record's own shape.
            profile_method: How the profile was produced.
            profile_method_version: Version of that method.
            row_count: Rows observed.
            size_bytes: Size of the representation read.
            distribution: The per-profile distribution summary.
            required: Raise on failure rather than marking control unavailable.
        """
        self._call("enrich_data_profile", {
            "data_profile_id":        int(data_profile_id),
            "source_hash":            source_hash,
            "profile_schema_version": profile_schema_version,
            "profile_method":         profile_method,
            "profile_method_version": profile_method_version,
            "row_count":              row_count,
            "size_bytes":             size_bytes,
            "distribution":           distribution,
        }, required=required)

    def insert_data_profile(self, data_profile_key: str, field_count: int,
                            header_definition: str, row_count: int,
                            file_manifest_id: int,
                            source_hash: Optional[str] = None,
                            profile_schema_version: Optional[int] = None,
                            profile_method: Optional[str] = None,
                            profile_method_version: Optional[str] = None,
                            size_bytes: Optional[int] = None,
                            distribution: Optional[dict[str, Any]] = None,
                            required: bool = True) -> dict[str, Any]:
        """Tie one file to its profile and its type, in one transaction.

        Three writes that are ONE RESPONSIBILITY and must not commit partially:
        resolve or create the profile, resolve or create the file type that
        links to it, and stamp ``file_manifest.file_type_id``. Each Control call
        is its own transaction, so they cannot be separate calls -- a profile
        without its type, or a type without its stamp, is a half-done unit of
        work that every reader sees and that the run which wrote it calls done.

        Idempotent by identity: profiling the same group again resolves the
        profile that exists rather than making a second one, and creation
        provenance is stamped only on the insert that created it.

        The natural key is installation_id, field_count, data_profile_key and
        header_definition. Those are required arguments rather than optional
        ones because their columns are NOT NULL and they take part in the
        match -- an omitted one would be refused by the routine, not defaulted.

        ``field_count`` is the number of COLUMNS. It varies with the layout,
        which is what a profile is identified by, and is constant across
        deliveries of the same feed. ``row_count`` is the number of ROWS one
        delivery carried -- an attribute, not identity, and required only
        because its column is NOT NULL and the profiler always measures it.

        ``header_definition`` is the header TEXT -- the line the file carried --
        not a JSON wrapper around it.

        ``file_manifest_id`` is THE FILE, and it is required. Without it the
        routine resolves a profile, returns an id and records nothing about
        which file it describes.

        installation_id is deliberately absent from this signature. The
        procedure map declares it and resolves it off the Control property, as
        it does run_id. A parameter here would be a second source for a value
        the binding already supplies.

        Values, never an object. What the profiler produced is taken apart where
        it is understood, and each fact arrives here under its own name.

        Returns:
            ``o_data_profile_id`` and ``o_file_type_id``, or an empty mapping
            when control is unavailable and the call was not required.
        """
        rows = self._call_rows("insert_data_profile", {
            "data_profile_key":       str(data_profile_key),
            "field_count":            int(field_count),
            "header_definition":      str(header_definition),
            "row_count":              int(row_count),
            "file_manifest_id":       int(file_manifest_id),
            "source_hash":            source_hash,
            "profile_schema_version": profile_schema_version,
            "profile_method":         profile_method,
            "profile_method_version": profile_method_version,
            "size_bytes":             size_bytes,
            "distribution":           distribution,
        }, required=required)
        return dict(rows[0]) if rows else {}

    #: The field columns a reading carries, in the order the routine takes them.
    #: Named here so the caller states each one rather than handing over a row.
    DATA_PROFILE_FIELD_COLUMNS = (
        "ordinal", "detected_type", "blank_count", "min_length", "max_length",
        "min_decimal_places", "max_decimal_places", "min_numeric", "max_numeric",
        "min_date", "max_date", "sample_values", "null_like_values",
        "constant_value", "prepared_name",
    )

    def insert_data_profile_field(self, data_profile_id: int, field_name: str,
                                  data_profile_field_type: str,
                                  required: bool = True, **values: Any) -> None:
        """One field reading, written only if that reading is not already there.

        A field is missing when (data_profile_id, field_name,
        data_profile_field_type) is absent, so a half-written profile is
        completed and a row that exists is never rewritten.
        """
        self._call("insert_data_profile_field", {
            "data_profile_id":         int(data_profile_id),
            "field_name":              str(field_name),
            "data_profile_field_type": str(data_profile_field_type),
            **{name: values.get(name) for name in self.DATA_PROFILE_FIELD_COLUMNS},
        }, required=required)

    def data_profile_fields_complete(self, data_profile_id: int,
                                     required: bool = True) -> bool:
        """Whether this profile's field rows are all there.

        Complete means COUNTED, not present: clear and redacted are each
        counted against the profile's own field_count. A half-written set is a
        state the system can genuinely be in --
        ``p_data_profile_field_ins`` carries ON CONFLICT DO NOTHING, and each
        control call is its own transaction, so the profile row commits before
        its fields. An existence test would call such a profile finished and
        nothing would ever complete it.

        False when the profile does not exist. A profile that is not there
        certainly has no fields, and the caller's next move is the same either
        way.
        """
        rows = self._call_rows("get_data_profile_field_status", {
            "data_profile_id": int(data_profile_id),
        }, required=required)
        if not rows:
            return False
        return bool(dict(rows[0]).get("is_complete"))

    def maintain_transform(self, file_type_id: Optional[int] = None,
                           action: str = "ensure",
                           transform_id: Optional[int] = None,
                           transform_name: Optional[str] = None,
                           column_source: Optional[str] = None,
                           required: bool = True) -> None:
        """Maintain a file type's transforms through the one routine that does.

        **The routine owns the work, and this owns none of it.**
        ``control.p_transform_maintain`` creates, regenerates, renames and sets
        the default of transforms under set-based rules; there is no SQL here
        and no second copy of those rules in Python.

        Args:
            file_type_id: The file type acted on -- required for every action.
                It is the identity: the routine derives the installation from
                it, and refuses a transform_id that does not belong to it.
            action: ``ensure`` (profiling's: for a type with no transform,
                create the prepared/sanitized pair; existing transforms are
                left as they are), ``reset`` (re-create, in place, the type's
                transform generated from ``column_source``), ``name_change``,
                ``make_default``, ``clear_default`` or ``new``.
            transform_id: The transform ``name_change`` / ``make_default`` /
                ``clear_default`` act on.
            transform_name: The name ``name_change`` sets, or ``new`` gives.
            column_source: The generated SQL form -- ``field_name`` or
                ``prepared_name`` -- that ``reset`` and ``new`` require.
            required: True, like the other profile writes: a call that cannot
                be made is a fault rather than a capability to skip.

        EVERY VALUE IS SENT, None where not given. The binding declares an
        input for each, and the procedure map refuses an input that is
        missing from the call (``_resolve_value``) -- so a value left out is a
        failed call, not a NULL. No installation is sent or bound: the routine
        derives it from file_type_id.
        """
        self._call("maintain_transform", {
            "file_type_id":   None if file_type_id is None else int(file_type_id),
            "action":         str(action),
            "transform_id":   None if transform_id is None else int(transform_id),
            "transform_name": transform_name,
            "column_source":  column_source,
        }, required=required)

    def append_file_mutation(self, file_manifest_id: int, record_type: str,
                             action: str, status: Optional[str] = None,
                             source_record_id: Optional[int] = None,
                             run_log_id: Optional[int] = None,
                             path: Optional[str] = None,
                             deleted_in: Optional[int] = None,
                             deleted_ts: Optional[str] = None,
                                   producer: Optional[dict[str, Any]] = None,
                             conversion: Optional[dict[str, Any]] = None,
                             # Text: the reason, as the column holds it.
                             result: Optional[str] = None,
                             rollback: Optional[dict[str, Any]] = None,
                             classification: Optional[dict[str, Any]] = None,
                             clear_profile: Optional[dict[str, Any]] = None,
                             redacted_profile: Optional[dict[str, Any]] = None,
                             base_path: Optional[str] = None,
                             transform_id: Optional[int] = None,
                             transform_snapshot: Optional[dict[str, Any]] = None,
                             destination: Optional[dict[str, Any]] = None,
                             table_name: Optional[str] = None,
                             required: bool = True) -> Optional[int]:
        """Append one event to a file's history.

        The step that executed the action is not passed. The routine opens its
        own batch step and records that on the row, so what is stored is the
        database call that created the mutation rather than the application
        step above it -- which is the parent, and travels as
        ``in_parent_batch_step_id`` like every other governed call.

        ``table_name`` is the table a load wrote, as ``schema.table``
        (backlog 1335); None for a mutation that wrote no table.
        """
        return self._call("insert_file_mutation", {
            "file_manifest_id":  file_manifest_id,
            "source_record_id":  source_record_id,
            "record_type":       record_type,
            "action":            action,
            "run_log_id": run_log_id,
            "path":              path,
            "status":            status,
            "deleted_in":        deleted_in,
            "deleted_ts":        deleted_ts,
            "producer":          producer,
            "conversion":        conversion,
            "result":            result,
            "rollback":          rollback,
            "classification":    classification,
            "clear_profile":     clear_profile,
            "redacted_profile":  redacted_profile,
            "base_path":         base_path,
            "transform_id":       transform_id,
            "transform_snapshot": transform_snapshot,
            "destination":        destination,
            "table_name":         table_name,
        }, required=required)

    def get_current_classification(self, file_manifest_id: Optional[int] = None,
                                   required: bool = True) -> list[dict[str, Any]]:
        """Return what a file is classified as now, or every classified file.

        Classification is computed from the file's history rather than stored on
        the file, so it is asked for by name. Which of a file's classification
        events is the current one is the database's answer, decided in one
        routine -- a caller that re-derived it here would be a second authority
        on the same question.
        """
        return self._call_rows("get_current_classification",
                               {"file_manifest_id": file_manifest_id},
                               required=required)

    def get_file_manifest(self, file_manifest_id: int,
                          required: bool = True) -> Optional[dict[str, Any]]:
        """Return one file's current state, or None when it was never recorded.

        The routine returns the manifest's flat projection -- one row per
        mutation x profile field x transform column -- and this reduces it to
        the control.file_manifest row callers have always received. The
        manifest's own columns repeat unchanged on every row of one manifest,
        so the first row carries them; they are read by their manifest_* names
        (see _FILE_MANIFEST_COLUMNS), never by the plain names the projection
        gives the working mutation.
        """
        rows = self.get_file_manifests(file_manifest_id=file_manifest_id, required=required)
        if not rows:
            return None
        first = rows[0]
        return {column: first[source] for column, source in _FILE_MANIFEST_COLUMNS}

    def get_file_manifests(
        self,
        *,
        installation_id: Optional[int] = None,
        file_manifest_id: Optional[int] = None,
        file_mutation_id: Optional[int] = None,
        operation: Optional[str] = None,
        source_name: Optional[str] = None,
        effective_mutation: bool = False,
        required: bool = True,
    ) -> list[dict[str, Any]]:
        """The governed manifest retrieval contract: f_file_manifest_get's rows.

        The one route to control.f_file_manifest_get (backlog 618), through the
        one ``get_file_manifest`` binding. Every filter the binding declares is
        sent, absent ones as None, because the map refuses a declared input that
        was not supplied. Which files and which mutation the filters select is
        the routine's decision; see its header.

        ``installation_id`` is sent only when given. Otherwise the binding reads
        it off :attr:`installation_id` -- this object's context -- exactly as it
        does for every installation-scoped selector.

        Returns:
            The flat rows, one per selected mutation x profile field x
            transform column, each file's rows contiguous.
        """
        values: dict[str, Any] = {
            "file_manifest_id": file_manifest_id,
            "file_mutation_id": file_mutation_id,
            "operation": operation,
            "source_name": source_name,
            "effective_mutation": effective_mutation,
        }
        if installation_id is not None:
            values["installation_id"] = installation_id
        return self._call_rows("get_file_manifest", values, required=required)

    def find_file_manifest(self, path: Optional[str] = None,
                           checksum_sha256: Optional[str] = None,
                           source_name: Optional[str] = None,
                           file_name: Optional[str] = None,
                           limit: int = 100,
                           required: bool = True) -> list[dict[str, Any]]:
        """Return files matching every filter given. A NULL filter is not one."""
        return self._call_rows("find_file_manifest", {
            "path": path, "checksum_sha256": checksum_sha256,
            "source_name": source_name, "file_name": file_name, "limit": limit,
        }, required=required)

    def list_file_manifest(self, required: bool = True) -> list[dict[str, Any]]:
        """Return every current file, in order. No filter, no cap."""
        return self._call_rows("list_file_manifest", {}, required=required)

    def find_files(self,
                   file_extensions: Optional[list[str]] = None,
                   classified: Optional[bool] = None,
                   action: Optional[str] = None,
                   status: Optional[str] = None,
                   current_only: bool = True,
                   converted: Optional[bool] = None,
                   record_type: Optional[str] = None,
                   conversion_operator: Optional[str] = None,
                   result_reason: Optional[str] = None,
                   source_name: Optional[str] = None,
                   required: bool = True) -> list[dict[str, Any]]:
        """Return governed files as the database sees them, filtered.

        Rows come from ``control.file_vw`` -- every mutation carrying the file
        it is a mutation of -- so a caller receives identity, static facts and
        current location together and joins nothing itself.

        ``current_only`` is what "where is this file now" means relationally:
        the latest surviving mutation per governed file. False returns the
        history instead.

        ``converted`` asks whether the file has ever been converted -- a fact
        about the file, recorded on the mutation that performed the conversion.
        False selects the work still to do. A NULL filter is not a filter.

        ``record_type`` names one kind of lifecycle record, and
        ``conversion_operator`` names the operator that performed a conversion.
        The second is about a mutation rather than a file: ``converted`` cannot
        say which mutation converted, or by what, and a caller wanting the
        output of one operator reads that mutation's ``path`` as the file.

        ``result_reason`` and ``source_name`` are the remaining facts a
        configured selection declares: why a mutation was written, and which
        configured source a file was inventoried from.
        """
        return self._call_rows("find_files", {
            "file_extensions": list(file_extensions) if file_extensions else None,
            "classified": classified,
            "action": action,
            "status": status,
            "current_only": current_only,
            "converted": converted,
            "record_type": record_type,
            "conversion_operator": conversion_operator,
            "result_reason": result_reason,
            "source_name": source_name,
        }, required=required)

    def call_rows(self, binding_name: str,
                  values: Optional[dict[str, Any]] = None
                  ) -> list[dict[str, Any]]:
        """Execute one row-producing binding the caller names, and return rows.

        The generic form of every read above: those name one binding each, and
        this takes the name from whoever is asking. It exists so a selector can
        be chosen by configuration -- a new one is then a routine and a binding,
        with no Python -- and the caller still never sees a database routine
        name. What that binding maps to, which parameters it has and how it is
        invoked stay in the procedure map.

        ``values`` are runtime variable names, as the map's ``input`` reads
        them, not database parameter names.

        The call is required. :meth:`_call_rows` returns no rows rather than
        raising when control is unavailable, which is right for logging -- a run
        does not stop because its log did -- but here it would report a
        disabled or unreachable database as an empty result set, which is
        exactly what "no work to do" looks like. A selection that cannot ask
        the question must not answer it.

        Parameters
        ----------
        binding_name : str
            A logical binding in the control procedure map.
        values : Optional[dict[str, Any]]
            Runtime values for that binding's declared inputs.

        Returns
        -------
        list[dict[str, Any]]
            The rows the routine returned.

        Raises
        ------
        ConfigError
            If the binding does not produce rows, or is not in the map.
        """
        binding = resolve_routine_binding(self._map, self._map_name, binding_name)
        if binding["result_mode"] != "dataset_result":
            raise ConfigError(
                f"control: binding '{binding_name}' declares result_mode "
                f"'{binding['result_mode']}', which produces no rows. "
                "call_rows requires a dataset_result binding."
            )
        return self._call_rows(binding_name, dict(values or {}), required=True)

    def run_log_record(self, run_log_id: int,
                       required: bool = True) -> Optional[dict[str, Any]]:
        """Return one run-log record, whole, or None.

        Carries the run it belongs to, because a reader looking at one record
        needs to know what it was part of.
        """
        rows = self._call_rows("find_run_log_record",
                               {"run_log_id": run_log_id},
                               required=required)
        return rows[0] if rows else None

    def run_log_records(self, run_id: int,
                        required: bool = True) -> list[dict[str, Any]]:
        """Return every record of one run, whole, in written order (#1954).

        The rows ``control.f_run_log_records`` answers; what each row means is
        ``RunLogRecord``'s.
        """
        return self._call_rows("find_run_log_records", {"run_id": run_id},
                               required=required)

    def file_profile(self, file_manifest_id: int, representation: str,
                     required: bool = True) -> Optional[dict[str, Any]]:
        """Return one file's profile document, for one representation.

        The document is composed in the view and returned whole. Which
        representation is a bound argument the routine chooses two fixed
        statements with -- not a name this builds, and not a filter applied
        afterwards on something that carried both.
        """
        rows = self._call_rows("find_file_profile",
                               {"file_manifest_id": file_manifest_id,
                                "representation": representation},
                               required=required)
        return rows[0] if rows else None

    def development_recipe(self, subject: str,
                           required: bool = True) -> Optional[dict[str, Any]]:
        """Return one recipe node as the document it reads as.

        The subject is the node's own, as the projection composed it: a recipe,
        or one of its sections. Which of those it names is the routine's to
        read, not this object's to parse -- and the routine assembles the
        document whole, so nothing is composed here. A second assembly would be
        a second answer to what a recipe looks like.
        """
        rows = self._call_rows("find_development_recipe",
                               {"subject": subject},
                               required=required)
        return rows[0] if rows else None

    def file_tree_nodes(self, parent_key: Optional[str] = None,
                        required: bool = True) -> list[dict[str, Any]]:
        """Return the children of one node in the File Manifest tree.

        The same shape as :meth:`run_tree_nodes`: one argument, the parent,
        whose key carries its own kind -- ``feed:<feed>``, ``file:<id>``,
        ``stage:<id>`` -- so a caller walking down passes back the ``node_key``
        it was given and never states what level it is on. ``None`` is the root.

        Which files a feed holds, which stages a file has and what each is
        called are the routine's; nothing here decides them.
        """
        return self._call_rows("find_file_tree_nodes",
                               {"parent_key": parent_key},
                               required=required)

    def run_tree_nodes(self, parent_key: Optional[str] = None,
                       required: bool = True) -> list[dict[str, Any]]:
        """Return the children of one node in the Run History tree.

        One argument, the parent, because a tree asks one question at a time.
        The key carries its own kind -- ``installation:<name>``, ``run:<id>``,
        ``record:<id>``, ``group:<run>:<anchor>:<subgroup>`` -- so a caller
        walking down passes back the ``node_key`` it was given and never states
        what level it is on. ``None`` is the root.

        Visibility, ancestry and grouping are the routine's; nothing here
        decides which records are drawn or what they are called.
        """
        return self._call_rows("find_run_tree_nodes",
                               {"parent_key": parent_key},
                               required=required)

    def file_history(self, file_manifest_id: int,
                     required: bool = True) -> list[dict[str, Any]]:
        """Return one file's mutations, oldest first."""
        return self._call_rows("find_file_mutation",
                               {"file_manifest_id": file_manifest_id},
                               required=required)

    def list_file_mutations(self, file_manifest_id: Optional[int] = None,
                            file_mutation_id: Optional[int] = None,
                            required: bool = True) -> list[dict[str, Any]]:
        """Return mutations in order: one mutation, one file's, or every one.

        A mutation is addressable on its own because it is what a File Manifest
        row stands for. Naming one narrows to it; naming neither returns them
        all, as it always did.
        """
        return self._call_rows("list_file_mutation",
                               {"file_manifest_id": file_manifest_id,
                                "file_mutation_id": file_mutation_id},
                               required=required)

    def files_for_run(self, run_id: int,
                      required: bool = True) -> list[dict[str, Any]]:
        """Return the files one run recorded, by the run's durable identity."""
        return self._call_rows("find_file_manifest_for_run",
                               {"run_id": run_id}, required=required)

    # -- rollback -----------------------------------------------------------
    #
    # A rollback is a record of its own, in control.file_mutation_rollback. The
    # request marks the set and returns it; completion closes the request whose
    # reversals all succeeded. The mutation rows themselves carry no rollback
    # state, so there is no queue here to read.

    def request_file_rollback(self, *,
                              file_mutation_id: Optional[int] = None,
                              file_manifest_id: Optional[int] = None,
                              batch_step_id: Optional[int] = None,
                              batch_id: Optional[int] = None,
                              run_id: Optional[int] = None,
                              scope: Optional[str] = None,
                              anchor_file_manifest_id: Optional[int] = None,
                              rollback_to_mutation_id: Optional[int] = None,
                              required: bool = True) -> list[dict[str, Any]]:
        """Return the rollback set for one scope. A read; nothing is marked.

        A named ``scope`` (file, run, file_type, batch_step, batch,
        installation) is resolved by the routine from its anchor -- the
        selected ``rollback_to_mutation_id``, or ``anchor_file_manifest_id``
        when a file was selected -- and every successful mutation of the
        scope's manifests is returned (backlog 612). Where each manifest is cut
        is ``FileManifest.rollback``'s, not the routine's.

        Exactly one scope is supplied. The routine writes nothing (backlog 640
        retired the request/complete marking): a preview and an execution read
        the same rows, so they cannot describe different reversals.

        A row that can be reversed carries the command that reverses it. One
        that cannot is still returned -- it is a fact about the rollback -- and
        carries no command.
        """
        # Scoped names, not the ambient ones: a supplied value outranks the run
        # context, so a plain `batch_step_id` here would be read as the ambient
        # step rather than the scope.
        return self._call_rows("request_file_rollback", {
            "file_mutation_id":         file_mutation_id,
            "rollback_file_manifest_id": file_manifest_id,
            "rollback_batch_step_id":   batch_step_id,
            "rollback_batch_id":        batch_id,
            "rollback_run_id":          run_id,
            "rollback_scope":           scope,
            "rollback_anchor_file_manifest_id": anchor_file_manifest_id,
            "rollback_to_mutation_id":  rollback_to_mutation_id,
        }, required=required)

    def delete_file_mutation(self, file_mutation_id: int, required: bool = True) -> None:
        """Delete one mutation record: the persistence half of reversing it.

        A forward mutation writes its record; reversing it deletes that record
        once its change is undone (FileManifest.rollback, backlog 612).
        """
        self._call("delete_file_mutation", {
            "file_mutation_id": int(file_mutation_id),
            "rollback_execution_run_id": self._execution_run_id(),
        }, required=required)

    def delete_file_manifest(self, file_manifest_id: int, required: bool = True) -> None:
        """Delete one governed file's manifest record.

        Only once every mutation of it has been reversed and deleted: the file
        is back to before it was governed (FileManifest.rollback, backlog 612).
        """
        self._call("delete_file_manifest", {
            "file_manifest_id": int(file_manifest_id),
            "rollback_execution_run_id": self._execution_run_id(),
        }, required=required)

    def _execution_run_id(self) -> Optional[int]:
        """The run performing a rollback, or None when there is not one.

        Not :meth:`run_id`, which refuses when the context carries no run: an
        invocation with no execution behind it is an ordinary case here, and the
        routines take NULL for it. The run being rolled back is a separate
        identity and travels as a scope.
        """
        return getattr(self._ctx, "run_id", None)
