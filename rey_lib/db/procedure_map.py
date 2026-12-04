"""
Generic database operation executor (db_utils).

The ONLY layer that understands the operation-map config shape. Apps request an
operation by map + binding name (or supply ad hoc SQL) and pass runtime values;
they never parse ``routine_bindings``/``sql_bindings``, dispatch mechanics,
engine SQL syntax, return extraction, or context output loading.

Execution targets and result modes
-----------------------------------
Every operation is ``execution_target + result_mode + inputs + optional output``:

    execution_target: routine | mapped_sql | adhoc_sql
    result_mode:      no_return | scalar_result | dataset_result

Config shape (list-based named records):

    procedure_maps:
      - name: control
        routine_bindings:
          - name: <logical name callers use>
            execution_target: routine        # optional; default routine
            routine: <schema>.<db routine>   # named here only; never in code
            routine_type: function           # function | procedure
            result_mode: scalar_result
            output: {variable: <ctx key>, load_to_ctx: <ctx key>}
            input: {<db param>: <ctx value>}
        sql_bindings:
          - name: start_batch
            execution_target: mapped_sql
            result_mode: scalar_result
            sql: "INSERT INTO control.batch (...) VALUES (:run_id, ...) RETURNING batch_id"
            output: {variable: batch_id, load_to_ctx: batch_id}
            input: {run_id: run_id}

``routine_type`` and ``result_mode`` are independent. A procedure is not a
routine that returns nothing -- it returns through OUT parameters, so all three
result modes are open to it:

    routine_type: procedure + no_return       -> CALL, nothing read back
    routine_type: procedure + scalar_result   -> CALL, first OUT parameter
    routine_type: procedure + dataset_result  -> CALL, the whole OUT row

That is what lets a routine record its own batch step and still return the id
it generated: only a procedure can open and close a step, and previously only a
function could give the caller a value back.

Ad hoc SQL is not registered; it is supplied at execution time via the step
config (``sql_text`` + ``result_mode`` + ``input``).

Legacy compatibility (isolated here, never in app code): the old ``actions``
dict shape, ``call_type: function|procedure`` and ``function_with_return |
procedure_no_return``, and ``return_variable`` normalize into the new shape:

    function_with_return -> execution_target=routine, routine_type=function, result_mode=scalar_result
    procedure_no_return  -> execution_target=routine, routine_type=procedure, result_mode=no_return
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from rey_lib.logs import AppLogger
from rey_lib.config.ctx import find_by_name
from rey_lib.db.database_objects import DatabaseFunction, DatabaseProcedure
from rey_lib.db.db_adapter import DBAdapter
from rey_lib.errors.error_utils import AppError, ConfigError, DatabaseError
from rey_lib.logs import log_sql_execution

__all__ = [
    "get_procedure_map",
    "resolve_routine_binding",
    "resolve_sql_binding",
    "ProcedureMap",
    "execute_operation",
]

_logger = AppLogger(__name__)

_db = DBAdapter()

_SUPPORTED_EXECUTION_TARGETS = {"routine", "mapped_sql", "adhoc_sql"}
_SUPPORTED_RESULT_MODES = {"no_return", "scalar_result", "dataset_result"}
_LEGACY_CALL_TYPE_ALIASES = {"function": "function_with_return", "procedure": "procedure_no_return"}
_LEGACY_CALL_TYPE_TO_ROUTINE = {
    "function_with_return": ("function", "scalar_result"),
    "procedure_no_return": ("procedure", "no_return"),
}


# ---------------------------------------------------------------------------
# Map / connection resolution
# ---------------------------------------------------------------------------

def get_procedure_map(ctx: Any, map_name: str) -> Any:
    """Return the named operation-map record from ``ctx.procedure_maps``.

    A map is a routine contract and nothing else. It declares which routines
    exist and how they are called; **which database they run on is the
    caller's**, taken as a shared ``Connection`` through
    ``rey_lib.db.connection.shared_connection``.

    Raises
    ------
    ConfigError
        If ``ctx.procedure_maps`` is absent, the named map is not found, or the
        map carries a ``connection_name``.
    """
    maps = getattr(ctx, "procedure_maps", None)
    if not maps:
        raise ConfigError(
            "procedure_map: ctx.procedure_maps is not configured. "
            "Add procedure_maps.yaml to the config include path."
        )
    found = find_by_name(list(maps), map_name)
    if found is None:
        raise ConfigError(
            f"procedure_map: map '{map_name}' not found in ctx.procedure_maps."
        )
    # Inverted deliberately. This guard used to require connection_name; a map
    # bound to one connection cannot be run against a second database without
    # duplicating its bindings, and it hid connection ownership inside a routine
    # contract. Refusing the field is what stops the coupling returning quietly.
    if _get(found, "connection_name"):
        raise ConfigError(
            f"procedure_map: map '{map_name}' carries connection_name. A map is a "
            "routine contract; the caller chooses the connection. Remove the field "
            "and name the connection where the routine is called."
        )
    return found


# ---------------------------------------------------------------------------
# Binding resolution (normalized, fail-closed)
# ---------------------------------------------------------------------------

def _log_execution(binding: Any) -> bool:
    """Whether a successful call to this routine records SQL_EXECUTION.

    Absent means true. Only an explicit ``false`` turns it off, so a binding
    that says nothing about logging keeps logging.
    """
    declared = _get(binding, "log_execution")
    return True if declared is None else bool(declared)


def resolve_routine_binding(map_cfg: Any, map_name: str, routine_name: str) -> dict[str, Any]:
    """Return a normalized routine binding for ``routine_name``.

    Normalized dict:
    ``{procedure_map_name, name, execution_target, routine, routine_type,
    result_mode, inputs, output, log_execution, failure_output}``. Derives
    ``routine_type``/``result_mode`` from a legacy ``call_type`` when present.
    Fails closed on the usual structural problems, on a ``scalar_result``
    binding without ``output.variable``, and on a ``failure_output`` declared by
    a binding that is not ``dataset_result``.

    ``failure_output`` (#2081) names the output a routine reports a failure in
    when it answers the failure rather than raising it. Only a ``dataset_result``
    binding receives every output, so only one can declare it. Absent means none:
    the binding behaves as before.

    ``log_execution: false`` suppresses **successful** ``SQL_EXECUTION`` logging
    only. Failures are invariant and always recorded. A routine called once per
    row -- a per-file manifest or mutation write -- reports the same fact on
    every call and doubles the run log to say it; the step that owns the work is
    already in the log. Absent means true, so a binding that says nothing keeps
    logging.
    """
    bindings = _get(map_cfg, "routine_bindings")
    if bindings is None:
        bindings = _normalize_legacy_actions(_get(map_cfg, "actions"), map_name)
    binding = _find_binding(bindings, map_name, routine_name, "routine_bindings")

    routine = _get(binding, "routine")
    if not routine:
        raise ConfigError(
            f"procedure_map: routine binding '{routine_name}' in map '{map_name}' "
            "is missing 'routine'."
        )

    routine_type = _get(binding, "routine_type")
    result_mode = _get(binding, "result_mode")
    call_type = _get(binding, "call_type")
    if call_type:
        canonical = _LEGACY_CALL_TYPE_ALIASES.get(str(call_type), str(call_type))
        legacy = _LEGACY_CALL_TYPE_TO_ROUTINE.get(canonical)
        if legacy is None:
            raise ConfigError(
                f"procedure_map: unsupported call_type '{call_type}' for routine "
                f"'{routine_name}' in map '{map_name}'."
            )
        routine_type = routine_type or legacy[0]
        result_mode = result_mode or legacy[1]

    result_mode = _validate_result_mode(result_mode, routine_name, map_name)
    if result_mode == "scalar_result" and not _get(_get(binding, "output"), "variable"):
        raise ConfigError(
            f"procedure_map: routine '{routine_name}' in map '{map_name}' is "
            "'scalar_result' but has no 'output.variable'."
        )
    failure_output = _get(binding, "failure_output")
    if failure_output is not None and result_mode != "dataset_result":
        raise ConfigError(
            f"procedure_map: routine '{routine_name}' in map '{map_name}' declares "
            "'failure_output' but is not 'dataset_result', so it would not receive it."
        )

    return {
        "procedure_map_name": map_name,
        "name": routine_name,
        "execution_target": "routine",
        "routine": str(routine),
        "routine_type": str(routine_type) if routine_type else "",
        "result_mode": result_mode,
        "inputs": _binding_inputs(binding),
        "output": _get(binding, "output"),
        "log_execution": _log_execution(binding),
        "failure_output": str(failure_output) if failure_output is not None else None,
    }


def resolve_sql_binding(map_cfg: Any, map_name: str, binding_name: str) -> dict[str, Any]:
    """Return a normalized mapped-SQL binding for ``binding_name``.

    Normalized dict:
    ``{procedure_map_name, name, execution_target, sql, result_mode, inputs,
    output}``. Fails closed on missing ``sql``, unsupported ``result_mode``, or
    a ``scalar_result`` binding without ``output.variable``.
    """
    bindings = _find_binding(_get(map_cfg, "sql_bindings"), map_name, binding_name,
                             "sql_bindings")
    sql = _get(bindings, "sql")
    if not sql:
        raise ConfigError(
            f"procedure_map: sql binding '{binding_name}' in map '{map_name}' "
            "is missing 'sql'."
        )
    result_mode = _validate_result_mode(_get(bindings, "result_mode"), binding_name, map_name)
    if result_mode == "scalar_result" and not _get(_get(bindings, "output"), "variable"):
        raise ConfigError(
            f"procedure_map: sql binding '{binding_name}' in map '{map_name}' is "
            "'scalar_result' but has no 'output.variable'."
        )
    return {
        "procedure_map_name": map_name,
        "name": binding_name,
        "execution_target": "mapped_sql",
        "sql": str(sql),
        "result_mode": result_mode,
        "inputs": _binding_inputs(bindings),
        "output": _get(bindings, "output"),
    }


def _find_binding(bindings: Any, map_name: str, name: str, section: str) -> Any:
    """Return the uniquely-named binding from a bindings list, fail-closed."""
    bindings = list(bindings) if isinstance(bindings, (list, tuple)) else None
    if not bindings:
        raise ConfigError(f"procedure_map: map '{map_name}' has no '{section}' list.")
    names = [str(_get(b, "name", "") or "") for b in bindings]
    if "" in names:
        raise ConfigError(
            f"procedure_map: map '{map_name}' has a {section} entry without a 'name'."
        )
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ConfigError(
            f"procedure_map: map '{map_name}' has duplicate {section} name(s): "
            f"{', '.join(duplicates)}."
        )
    binding = next((b for b, n in zip(bindings, names) if n == name), None)
    if binding is None:
        raise ConfigError(
            f"procedure_map: binding '{name}' not found in {section} of map '{map_name}'."
        )
    return binding


def _validate_result_mode(result_mode: Any, name: str, map_name: str) -> str:
    """Return a validated result_mode, failing closed when missing/unsupported."""
    if not result_mode:
        raise ConfigError(
            f"procedure_map: binding '{name}' in map '{map_name}' is missing "
            "'result_mode' (or a legacy 'call_type')."
        )
    if str(result_mode) not in _SUPPORTED_RESULT_MODES:
        raise ConfigError(
            f"procedure_map: unsupported result_mode '{result_mode}' for binding "
            f"'{name}' in map '{map_name}'. Use one of {sorted(_SUPPORTED_RESULT_MODES)}."
        )
    return str(result_mode)


def _binding_inputs(binding: Any) -> Any:
    """Return a binding's input map, accepting 'input' or legacy 'inputs'."""
    inputs = _get(binding, "input")
    return inputs if inputs is not None else _get(binding, "inputs")


def _normalize_legacy_actions(actions: Any, map_name: str) -> Optional[list[dict[str, Any]]]:
    """Normalize the legacy ``actions`` dict into routine bindings (compat only)."""
    if actions is None:
        return None
    _logger.warning(
        "procedure_map: map '%s' uses the legacy 'actions' shape; migrate to "
        "'routine_bindings'.", map_name,
    )
    bindings: list[dict[str, Any]] = []
    for name, cfg in _items(actions):
        binding: dict[str, Any] = {
            "name": str(name),
            "routine": _get(cfg, "routine"),
            "call_type": _get(cfg, "call_type"),
            "input": _get(cfg, "inputs"),
        }
        return_variable = _get(cfg, "return_variable")
        if return_variable:
            binding["output"] = {"variable": return_variable, "load_to_ctx": return_variable}
        bindings.append(binding)
    return bindings


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def execute_operation(
    ctx: Any, run_log,
    conn: Any,
    operation_map: str,
    config: Any,
    values: dict[str, Any],
    run_ctx: Any = None,
) -> dict[str, Any]:
    """Execute one generic database operation from a workflow step config.

    Dispatches on ``config.execution_target`` (routine | mapped_sql | adhoc_sql).
    Routine and mapped-SQL bindings are resolved by name from ``operation_map``;
    ad hoc SQL is supplied inline via ``config.sql_text``.

    Raises
    ------
    ConfigError
        On unsupported/absent execution target, missing binding, unsupported
        result mode, missing required input, or attempted SQL interpolation.
    """
    target = _get(config, "execution_target")
    if not target:
        raise ConfigError("procedure_map: operation config is missing 'execution_target'.")
    if str(target) not in _SUPPORTED_EXECUTION_TARGETS:
        raise ConfigError(
            f"procedure_map: unsupported execution_target '{target}'. Use one of "
            f"{sorted(_SUPPORTED_EXECUTION_TARGETS)}."
        )

    if target == "routine":
        binding_name = _get(config, "binding") or _get(config, "routine")
        procedure = ProcedureMap.resolve(
            conn, get_procedure_map(ctx, operation_map), operation_map, str(binding_name),
        )
        return procedure.call(conn, values, run_log, run_ctx=run_ctx)

    if target == "mapped_sql":
        binding = resolve_sql_binding(get_procedure_map(ctx, operation_map),
                                      operation_map, str(_get(config, "binding")))
        return _execute_sql(ctx, run_log, conn, operation_map, binding["name"], binding["sql"],
                            binding["result_mode"], binding["inputs"],
                            binding["output"], values, run_ctx)

    # adhoc_sql
    sql_text = _get(config, "sql_text")
    if not sql_text:
        raise ConfigError("procedure_map: adhoc_sql operation is missing 'sql_text'.")
    result_mode = _validate_result_mode(_get(config, "result_mode"), "adhoc_sql", operation_map)
    return _execute_sql(ctx, run_log, conn, operation_map, "adhoc_sql", str(sql_text), result_mode,
                        _get(config, "input") if _get(config, "input") is not None
                        else _get(config, "inputs"),
                        _get(config, "output"), values, run_ctx)


@dataclass(frozen=True)
class ProcedureMap:
    """How Rey uses one database routine: one action of a procedure map (backlog 822).

    Rey integration policy, not a database object. It names the action and the
    canonical routine it resolved, and holds the policy the map states for it:
    where each parameter's value comes from, how a procedure's outputs are used,
    what is written back to the run context, and whether a success is logged.
    The routine itself -- its identity, parameters, return characteristics and
    invocation -- is the canonical :class:`DatabaseProcedure` or
    :class:`DatabaseFunction`, which executes the call.

    The map in context is the configuration source and is read once, by
    :meth:`resolve`. This object owns the resolved copy for its lifetime; no
    call reads the map from context again.
    """

    map_name: str
    action: str
    routine: DatabaseProcedure | DatabaseFunction
    inputs: Mapping[str, str] | None
    result_mode: str
    output: Any
    log_execution: bool
    #: The output a routine reports a failure in, as the binding declares it (#2081).
    failure_output: str | None = None

    @classmethod
    def resolve(cls, conn: Any, map_cfg: Any, map_name: str, action: str, *,
                logged: bool = True) -> "ProcedureMap":
        """Read one action from a procedure map and resolve its routine (backlog 822).

        The routine is the canonical object its provider lists. What the map
        states about the routine is checked against it here, once: its kind, a
        function's result against whether it returns rows, and the mapped
        parameters through the routine's own argument check.

        ``logged`` False is a resolution its caller does not record (#1989): the
        run log's own persistence, which must not produce records to persist.

        Raises:
            ConfigError: When the binding is malformed, the routine does not
                exist or is ambiguous, or the map disagrees with the routine.
        """
        binding = resolve_routine_binding(map_cfg, map_name, action)
        inputs = binding["inputs"]
        if inputs is not None and not _is_mapping(inputs):
            if logged:
                _logger.debug("procedure_map: refusing %s.%s: input is not a mapping",
                              map_name, action)
            raise ConfigError(
                f"procedure_map: binding '{action}' in map '{map_name}' has a "
                "non-mapping 'input'."
            )
        # An undeclared kind has always been called as a function.
        owner = DatabaseProcedure if binding["routine_type"] == "procedure" else DatabaseFunction
        if logged:
            _logger.debug("procedure_map: resolving %s.%s -> %s",
                          map_name, action, binding["routine"])
        routine = owner.resolve(conn, binding["routine"], _db, logged=logged)
        result_mode = binding["result_mode"]
        if owner is DatabaseFunction and routine.returns_rows is not None and \
                routine.returns_rows != (result_mode == "dataset_result"):
            if logged:
                _logger.debug("procedure_map: refusing %s.%s: result_mode %s disagrees "
                              "with the routine", map_name, action, result_mode)
            raise ConfigError(
                f"procedure_map: binding '{action}' in map '{map_name}' declares "
                f"'{result_mode}', but {binding['routine']} "
                f"{'returns rows' if routine.returns_rows else 'returns one value'}."
            )
        # Every value a call passes comes through this mapping, so the routine's
        # own check of those names holds for every call this action makes.
        routine.check_arguments(str(param) for param, _ in _items(inputs or {}))
        # A declared failure output is one the routine gives back (#2081).
        failure_output = binding["failure_output"]
        if failure_output is not None and \
                failure_output not in {one.name for one in routine.outputs}:
            if logged:
                _logger.debug("procedure_map: refusing %s.%s: failure_output %s is not "
                              "an output", map_name, action, failure_output)
            raise ConfigError(
                f"procedure_map: binding '{action}' in map '{map_name}' declares "
                f"failure_output '{failure_output}', which is not an output of "
                f"{binding['routine']}."
            )
        return cls(
            map_name=map_name, action=action, routine=routine,
            inputs=dict(_items(inputs)) if inputs is not None else None,
            result_mode=result_mode, output=binding["output"],
            log_execution=binding["log_execution"], failure_output=failure_output,
        )

    def call(
        self, conn: Any, values: dict[str, Any], run_log: Any, run_ctx: Any = None, *,
        run: Any = None, logged: bool = True,
    ) -> dict[str, Any]:
        """Call the routine with this action's policy applied, and capture its output.

        Each mapped parameter takes its value from ``values``, else from
        ``run_ctx``. The routine executes the call. A procedure's outputs are
        used as the map says -- the first as the result (``scalar_result``),
        all as one row (``dataset_result``), or none (``no_return``); a
        function answers its value or rows. ``output.load_to_ctx`` writes the
        result onto ``run_ctx``. Failures are always logged; a success is
        logged unless the map declines it.

        ``run_ctx`` is the binding target -- the object ``input`` reads
        unsupplied values from and ``output.load_to_ctx`` writes results onto.
        It is not required to be the application context.

        ``logged`` False is the run log's own persistence (#1989), and only that:
        the caller passes no run log and the call emits no diagnostic record, so
        writing a record produces no record to write. Every other call keeps its
        diagnostics whether or not it has a run log. ``run`` is the step Run the
        call belongs to; its SQL_EXECUTION record is that Run's (#1989).
        """
        # TEMPORARY timing (user, 2026-11-04): step the 30 s before a routine runs.
        t_bind = time.monotonic()
        named_params = _bind_inputs(self.inputs, values, run_ctx, self.map_name, self.action)
        if logged:
            _logger.debug("procedure_map timing: %s bind inputs %.3fs",
                          self.action, time.monotonic() - t_bind)
        routine_name = f"{self.routine.identity.schema}.{self.routine.identity.name}"
        routine_type = "procedure" if isinstance(self.routine, DatabaseProcedure) else "function"
        result_mode = self.result_mode

        if logged:
            _logger.debug(
                "procedure_map: %s.%s -> %s(%s) [%s]",
                self.map_name, self.action, routine_name, list(named_params), result_mode,
            )

        t0 = time.monotonic()
        outputs: dict[str, Any] = {}
        rows: Optional[list[dict[str, Any]]] = None
        try:
            returned = self.routine.call(conn, named_params, _db, logged=logged)
            if logged:
                _logger.debug("procedure_map timing: %s routine %.3fs",
                              self.action, time.monotonic() - t0)
            # What the answer means is map semantics, and stays here.
            if routine_type == "procedure":
                # A procedure returns through OUT parameters, so what it gives
                # back is decided by how the map uses it, not by the routine.
                # This is what lets a write record its own batch step and still
                # hand the caller the id it generated.
                if result_mode == "scalar_result":
                    # The first OUT parameter is the result, as a function's
                    # return value is. A converted routine declares its id first.
                    scalar = next(iter((returned or {}).values()), None)
                    outputs = _apply_output(scalar, self.output, values, run_ctx)
                elif result_mode == "dataset_result":
                    rows = [dict(returned)] if returned else []
            elif result_mode == "scalar_result":
                outputs = _apply_output(returned, self.output, values, run_ctx)
            elif result_mode == "dataset_result":
                rows = returned
            # A routine that answers its failure rather than raising it returned
            # normally, but its work failed (#2081): the binding names the output
            # that reports it. Raised here, before any success is recorded, so it is
            # logged and raised by the same failure path as any DatabaseError.
            if self.failure_output and rows:
                reported = rows[0].get(self.failure_output)
                if reported:
                    raise DatabaseError(f"{routine_name}: {reported}")
        except (ConfigError, DatabaseError) as exc:
            log_sql_execution(run_log, run=run,
                sql_label=self.action,
                operation="routine",
                status="cancelled" if getattr(exc, "cancelled", False) else "failed",
                duration_ms=int((time.monotonic() - t0) * 1000),
                # A driver's own message can quote a value; only rey_lib's is kept (#1357).
            error_message=str(exc) if isinstance(exc, AppError) else type(exc).__name__,
                safe_to_preview=False,
                procedure_map=self.map_name,
                routine=routine_name,
                routine_type=routine_type,
                result_mode=result_mode,
            )
            raise

        # Failures are logged unconditionally above. This is the success record,
        # and it is the only one a binding may decline. Only the logging is
        # skipped: what the call returns is the caller's contract and never
        # varies with it.
        if self.log_execution:
            log_sql_execution(run_log, run=run,
                sql_label=self.action,
                operation="routine",
                status="success",
                duration_ms=int((time.monotonic() - t0) * 1000),
                safe_to_preview=False,
                procedure_map=self.map_name,
                routine=routine_name,
                routine_type=routine_type,
                result_mode=result_mode,
                row_count=len(rows) if rows is not None else None,
                object_count=len(outputs) if outputs else None,
            )

        return {
            "procedure_map": self.map_name,
            "routine_name": self.action,
            "routine": routine_name,
            "execution_target": "routine",
            "result_mode": result_mode,
            "outputs": outputs,
            "rows": rows,
            "status": "success",
        }


def _execute_sql(
    ctx: Any, run_log,
    conn: Any,
    map_name: str,
    name: str,
    sql_text: str,
    result_mode: str,
    inputs: Any,
    output: Any,
    values: dict[str, Any],
    run_ctx: Any,
) -> dict[str, Any]:
    """Execute mapped/ad hoc SQL with bound inputs and a result mode."""
    named_params = _bind_inputs(inputs, values, run_ctx, map_name, name)
    _guard_no_interpolation(sql_text, named_params, map_name, name)
    if result_mode == "scalar_result" and not _get(output, "variable"):
        raise ConfigError(
            f"procedure_map: sql operation '{name}' in map '{map_name}' is "
            "'scalar_result' but has no 'output.variable'."
        )

    t0 = time.monotonic()
    outputs: dict[str, Any] = {}
    rows: Optional[list[dict[str, Any]]] = None
    execution_target = "adhoc_sql" if name == "adhoc_sql" else "mapped_sql"
    try:
        # The canonical execution path (#1683): bound by name, the result mode as mapped.
        from rey_lib.db.database_query import DatabaseQuery  # noqa: PLC0415

        results = DatabaseQuery(sql_text, named_params).run(
            conn, result_mode=result_mode, adapter=_db,
        )
        if result_mode == "scalar_result":
            outputs = _apply_output(next(iter(results[0].rows[0].values())), output,
                                    values, run_ctx)
        elif result_mode == "dataset_result":
            rows = [dict(row) for row in results[0].rows] if results else []
    except Exception as exc:
        log_sql_execution(run_log,
            sql_label=name,
            operation=execution_target,
            status="cancelled" if getattr(exc, "cancelled", False) else "failed",
            duration_ms=int((time.monotonic() - t0) * 1000),
            # A driver's own message can quote a value; only rey_lib's is kept (#1357).
            error_message=str(exc) if isinstance(exc, AppError) else type(exc).__name__,
            safe_to_preview=False,
            procedure_map=map_name,
            result_mode=result_mode,
        )
        raise

    log_sql_execution(run_log,
        sql_label=name,
        operation=execution_target,
        status="success",
        duration_ms=int((time.monotonic() - t0) * 1000),
        safe_to_preview=False,
        procedure_map=map_name,
        result_mode=result_mode,
        row_count=len(rows) if rows is not None else None,
        object_count=len(outputs) if outputs else None,
    )

    return {
        "procedure_map": map_name,
        "routine_name": name,
        "execution_target": execution_target,
        "result_mode": result_mode,
        "outputs": outputs,
        "rows": rows,
        "status": "success",
    }


def _apply_output(scalar: Any, output: Any, values: dict[str, Any], run_ctx: Any) -> dict[str, Any]:
    """Store a captured scalar into values[output.variable] and run_ctx[load_to_ctx]."""
    variable = str(_get(output, "variable"))
    if isinstance(values, dict):
        values[variable] = scalar
    load_to_ctx = _get(output, "load_to_ctx")
    if load_to_ctx and run_ctx is not None:
        setattr(run_ctx, str(load_to_ctx), scalar)
    return {variable: scalar}


def _bind_inputs(inputs: Any, values: dict[str, Any], run_ctx: Any,
                 map_name: str, name: str) -> dict[str, Any]:
    """Bind ``db/sql parameter -> runtime value`` from the input map.

    Fails closed when ``input`` is present but not a mapping, or when a mapped
    runtime variable is absent from both the supplied values and the run
    context (a present ``None`` value is a valid SQL NULL).
    """
    if inputs is None:
        return {}
    if not _is_mapping(inputs):
        raise ConfigError(
            f"procedure_map: binding '{name}' in map '{map_name}' has a "
            "non-mapping 'input'."
        )
    named: dict[str, Any] = {}
    for param, var_name in _items(inputs):
        named[str(param)] = _resolve_value(str(var_name), values, run_ctx, map_name, name)
    return named


def _resolve_value(var_name: str, values: dict[str, Any], run_ctx: Any,
                   map_name: str, name: str) -> Any:
    """Resolve a runtime value from supplied values then run context (fail-closed)."""
    if isinstance(values, dict) and var_name in values:
        return values[var_name]
    if run_ctx is not None and hasattr(run_ctx, var_name):
        return getattr(run_ctx, var_name)
    raise ConfigError(
        f"procedure_map: required input '{var_name}' for binding '{name}' in map "
        f"'{map_name}' is missing from the runtime context."
    )


def _guard_no_interpolation(sql_text: str, named_params: dict[str, Any],
                            map_name: str, name: str) -> None:
    """Fail closed if the SQL interpolates an input (``{param}``) instead of binding."""
    for param in named_params:
        if "{" + param + "}" in sql_text:
            raise ConfigError(
                f"procedure_map: sql operation '{name}' in map '{map_name}' appears "
                f"to interpolate '{param}'; use ':{param}' bind parameters instead."
            )


# ---------------------------------------------------------------------------
# Mapping/attribute access helpers (accept dict- or Namespace-like inputs)
# ---------------------------------------------------------------------------

def _get(obj: Any, key: str, default: Any = None) -> Any:
    """Return obj[key] / obj.key, or default."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _is_mapping(obj: Any) -> bool:
    """Return True for a dict- or Namespace-like mapping."""
    if isinstance(obj, dict):
        return True
    if isinstance(obj, (list, tuple, str, bytes)):
        return False
    return hasattr(obj, "items") or hasattr(obj, "__dict__")


def _items(obj: Any) -> list[tuple[Any, Any]]:
    """Return (key, value) pairs from a dict- or Namespace-like mapping."""
    if obj is None:
        return []
    if isinstance(obj, dict):
        return list(obj.items())
    if hasattr(obj, "items"):
        try:
            return list(obj.items())
        except Exception:  # noqa: BLE001 — fall through to attribute view
            pass
    if hasattr(obj, "__dict__"):
        return [(k, v) for k, v in vars(obj).items() if not k.startswith("_")]
    return []
