"""
PostgreSQL connection and execution layer.

Owns all PostgreSQL connections and control database calls. SQLAlchemy Core
owns generic execution; raw DBAPI cursors remain only for approved catalog
and DDL fallbacks.

Connection details are passed as a Namespace object resolved from ctx at
call time — this module has no knowledge of ctx structure or application
config layout. A password naming an environment variable is read here, as the
connection is opened, through the one resolver in rey_lib.config; ctx is
carried for that and is otherwise untouched. Passwords are never read from
YAML.

psycopg is an optional dependency. Install with:
    pip install 'psycopg[binary]'

Function calls (SELECT) and procedure calls (CALL) are kept separate to
match the PostgreSQL distinction between functions and procedures.

Public API
----------
get_connection(db_cfg, ctx=None)
    Return an internal-compatible Rey connection handle.
render_call(conn, call)
    Render one normalized RoutineCall in this dialect; it is executed through
    DatabaseQuery.run. The invocation shape is decided by the connector; this
    only writes it.
is_truncation_error(exc)
    Return True when exc is a PostgreSQL string truncation error.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import replace
from decimal import Decimal
from typing import Any, Callable, Iterable, Optional

from rey_lib.db.routine_call import InvocationShape, RoutineCall
from rey_lib.encryption import sha256_text
from rey_lib.errors.error_utils import AppError, ConfigError, DatabaseError
from rey_lib.errors.error_utils import UnsupportedDatabaseCapabilityError
from rey_lib.logs import AppLogger
from rey_lib.secrets import SecretResolver

__all__ = [
    "get_connection",
    "get_current_database",
    "list_database_objects",
    "render_call",
    "is_truncation_error",
]

_logger = AppLogger(__name__)

# PostgreSQL error code for string-data-right-truncation.
_TRUNCATION_SQLSTATE = "22001"


def _psycopg() -> Any:
    """Lazy-import Psycopg with a clear install hint if absent."""
    try:
        import psycopg  # noqa: PLC0415
        return psycopg
    except ImportError as exc:
        raise ConfigError(
            "psycopg is required for PostgreSQL connections. "
            "Install it with: pip install 'psycopg[binary]'"
        ) from exc


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


def _refuse_unsupported_autocommit(db_cfg: Any) -> None:
    """Refuse a configuration that asserts behaviour this provider does not give.

    PostgreSQL connections are autocommit by contract. Accepting
    ``autocommit: false`` and ignoring it would let a file claim a transaction
    lifecycle the runtime does not provide, which is worse than refusing it. A
    non-boolean is refused rather than coerced, for the same reason.
    """
    if not hasattr(db_cfg, "autocommit"):
        return
    setting = getattr(db_cfg, "autocommit", None)
    if setting is None:
        return
    name = getattr(db_cfg, "name", "<unnamed>")
    if not isinstance(setting, bool):
        raise ConfigError(
            f"postgres_utils: connection '{name}' sets autocommit to "
            f"{setting!r}; it must be a boolean."
        )
    if setting is False:
        raise ConfigError(
            f"postgres_utils: connection '{name}': PostgreSQL connections are "
            "always autocommit; autocommit: false is not supported."
        )


def get_connection(db_cfg: Any, *, ctx: Any = None,
                   credential: Optional[Callable[[], Any]] = None,
                   role: Optional[str] = None) -> Any:
    """
    Open a SQLAlchemy-backed connection from a connection config Namespace.

    Parameters
    ----------
    db_cfg : Any
        Connection config Namespace. Required fields: host, database, username
        (with a user credential: the governed role the connection executes as).
        Optional fields: port (default 5432), password.
    ctx : Any
        Application context, for the env declarations a password reference may
        name. The password is a secret field: empty means none, anything else is
        a secret reference resolved by the shared SecretResolver (#1532).
    credential : callable, optional
        Given by ConnectionOwner for a connection that must authenticate as the
        signed-in user (#1578): answers the user's current
        :class:`rey_lib.db.user_credential.UserCredential`. PostgreSQL's native
        authentication for it is PostgreSQL 18 OAuth: the connection logs in as
        the governed role the record names, with no password, over TLS, and every
        physical connect presents the user's access token as the OAuth bearer
        token -- so PostgreSQL records the person as system_user while the role
        governs what the connection may do.

    Returns
    -------
    ReyConnection
        Connection-like Rey handle with SQLAlchemy kept internal.

    Raises
    ------
    ConfigError
        If psycopg is not installed, required fields are missing, or a
        password names an environment variable that cannot be read now.
    DatabaseError
        If the connection attempt fails.
    """
    _psycopg()

    host     = getattr(db_cfg, "host",     None)
    port     = getattr(db_cfg, "port",     5432)
    database = getattr(db_cfg, "database", None)
    username = getattr(db_cfg, "username", None)
    password = getattr(db_cfg, "password", None)
    name     = getattr(db_cfg, "name", "<unnamed>")

    if credential is not None:
        return _oauth_connection(db_cfg, credential, role=role)
    if role is not None:
        raise ConfigError("A requested database role requires the signed-in user's credential.")

    if not host or not database or not username:
        raise ConfigError(
            f"postgres_utils: connection '{name}' is missing required fields "
            "(host, database, username)."
        )

    _refuse_unsupported_autocommit(db_cfg)

    try:
        from rey_lib.db._sqlalchemy import open_connection  # noqa: PLC0415

        return open_connection(
            "postgres",
            "postgresql+psycopg",
            host=str(host),
            port=int(port),
            database=str(database),
            username=str(username),
            # Resolved as the connection is opened, and held no longer than
            # the call that uses it.
            password=SecretResolver.for_context(ctx).resolve_optional(
                password, owner=f"connection '{name}' password") or "",
            # The contract, applied before any statement: these connections are
            # shared, and an implicit transaction left open by one failure made
            # every later consumer fail whatever its own SQL said.
            isolation_level="AUTOCOMMIT",
        )
    except Exception as exc:
        raise DatabaseError(
            f"postgres_utils: failed to connect to '{database}' on '{host}': {_reason(exc)}"
        ) from None


def _oauth_connection(db_cfg: Any, credential: Callable[[], Any],
                      *, role: Optional[str] = None) -> Any:
    """Open ``db_cfg`` as its governed role, authenticated by the signed-in user's token (#1578).

    PostgreSQL 18 OAuth, the native mechanism: no password; the role is the one
    caller requests, or the record names (``username``) when omitted. TLS is
    required, libpq is pointed at the
    issuer's discovery document, and the user's access token is presented as the
    bearer token on every physical connect. The server maps the token's identity
    to the role and records the person as system_user.
    """
    from sqlalchemy.exc import SQLAlchemyError  # noqa: PLC0415

    from rey_lib.db._sqlalchemy import open_connection  # noqa: PLC0415
    from rey_lib.db.postgres_oauth import oauth_bearer_hook  # noqa: PLC0415

    name = getattr(db_cfg, "name", "<unnamed>")
    host = getattr(db_cfg, "host", None)
    port = getattr(db_cfg, "port", 5432)
    database = getattr(db_cfg, "database", None)
    role = role if role is not None else getattr(db_cfg, "username", None)
    if not host or not database or not isinstance(role, str) or not role:
        raise ConfigError(
            f"postgres_utils: connection '{name}' is missing required fields "
            "(host, database, username -- the governed role it executes as)."
        )
    _refuse_unsupported_autocommit(db_cfg)
    current = credential()
    try:
        return open_connection(
            "postgres",
            "postgresql+psycopg",
            host=str(host),
            port=int(port),
            database=str(database),
            username=str(role),
            password=None,
            # With the full discovery URI libpq asks for the token at once.
            connect_args={"sslmode": "require",
                          "oauth_issuer": f"{current.issuer}/.well-known/openid-configuration",
                          "oauth_client_id": current.client_id},
            isolation_level="AUTOCOMMIT",
            # The credential current at each connect, not the one this opened with.
            presenting=lambda: oauth_bearer_hook().presenting(credential().access_token()),
        )
    except SQLAlchemyError as exc:
        raise DatabaseError(
            f"postgres_utils: failed to connect to '{database}' on '{host}' as "
            f"'{role}': {_reason(exc)}"
        ) from None


# ---------------------------------------------------------------------------
# Function and procedure calls
# ---------------------------------------------------------------------------


#: How each invocation shape is written in this dialect, and how its result is
#: read. The shape is decided by the connector; this only renders it.
_STATEMENT = {
    InvocationShape.PROCEDURE:       "CALL {routine}({arguments})",
    InvocationShape.SCALAR_FUNCTION: "SELECT {routine}({arguments})",
    InvocationShape.ROW_FUNCTION:    "SELECT * FROM {routine}({arguments})",
}


def render_call(conn: Any, call: RoutineCall) -> tuple[Any, dict[str, Any]]:
    """Render one normalized routine call in PostgreSQL: the statement and its values.

    Arguments are stated by name -- ``name => :name`` -- because the procedure
    map binds parameter names. Passing them positionally made the map's order
    load-bearing and its names decorative: a binding listing the right names in
    the wrong order put every value in the next parameter's slot, and one
    naming a parameter the routine does not declare failed with "procedure does
    not exist" instead of saying which name was wrong.

    Rendered here and executed by the routine through ``DatabaseQuery.run``
    (#1689), on the SQLAlchemy session this provider's statements run on. No
    commit and no rollback: one routine call is one statement, and the
    connection is in AUTOCOMMIT.

    Parameters
    ----------
    conn : Any
        Open Rey connection handle.
    call : RoutineCall
        The already-decided call. Nothing here inspects a result mode or
        chooses a statement form.

    Returns
    -------
    tuple
        The rendered statement and its adapted parameter values.
    """
    from sqlalchemy import text

    serialised = _adapt_parameters(call.arguments, call.parameter_types)
    arguments = ", ".join(f"{key} => :{key}" for key in serialised)
    sql = _STATEMENT[call.shape].format(routine=call.routine, arguments=arguments)
    return text(sql), serialised

#: The PostgreSQL types whose values are structured documents: json, jsonb.
_DOCUMENT_TYPE_OIDS = frozenset({114, 3802})

#: The most rows one page may hold where a column is a document. A document is
#: a whole structure per value, so the page is bounded before it is fetched.
_DOCUMENT_PAGE_SIZE = 50


def _column_kinds(description: Any) -> dict[str, str]:
    """The neutral kind of each column this driver's types can state.

    Read from ``cursor.description``, where ``type_code`` is the column's
    PostgreSQL type OID. Only ``"document"`` is stated; every other column is
    left unstated rather than given a kind this module would be guessing.
    """
    kinds: dict[str, str] = {}
    for column in description or []:
        code = getattr(column, "type_code", None)
        if code is None and len(column) > 1:
            code = column[1]
        if code in _DOCUMENT_TYPE_OIDS:
            kinds[str(column[0])] = "document"
    return kinds


def cancel_execution(conn: Any, driver: Any) -> None:
    """Send native cancellation to this operation's retained psycopg session."""
    driver.cancel_safe()


def execute_statements(
    conn: Any,
    sql_text: str,
    *,
    params: dict[str, Any] | None = None,
    limit: int | None = 1_000,
    result_mode: str = "dataset_result",
    commit: bool = False,
    inserted_key: bool = False,
    batch_size: int | None = None,
) -> list[Any]:
    """Execute SQL text as written and return every result set it exposes.

    A DBAPI cursor rather than ``exec_driver_sql``. Two reasons, and both are
    about the batch:

    - nothing is bound. The text is the reader's own, so ``text``'s ``:name``
      scan would break a definition body or any literal containing a colon,
      and a cursor binds nothing when given no parameters.
    - a batch has to be **traversed**. SQLAlchemy's result wraps the first set
      and closes its cursor once that set is exhausted or empty, so there is
      nothing left to advance; the driver's own cursor is what steps through
      the sequence PostgreSQL returned.

    PostgreSQL returns a response sequence per command. Psycopg 3 exposes every
    one of them through ``nextset``; psycopg2 exposed only the last and raised
    from ``nextset``, which is the whole of what this migration changed.

    ``params`` (#1683) are bound by name: SQLAlchemy compiles the text's ``:name``
    binds for this driver -- never ``::type`` casts -- and the values, adapted as
    this provider binds them (a mapping or list as jsonb), travel separately on
    the same cursor. Without parameters the text is sent exactly as written.
    ``limit=None`` reads every row. ``result_mode="scalar_result"`` answers one
    result holding the first row's single value, refused when there is no row or
    more than one value.

    ``result_mode="no_return"`` executes the text and collects nothing: no set is
    traversed and the answer is empty. Psycopg 3 raises from ``execute`` for a
    failure in any statement of the text (#656), so nothing is missed by not
    advancing.

    ``commit=True`` runs the text in a transaction the execution owns (#656): a
    ``BEGIN`` on the shared AUTOCOMMIT session, committed when the text succeeds,
    rolled back when it fails. A session already holding a caller transaction is
    refused before anything runs and that transaction is left untouched.
    Transaction control in the text is PostgreSQL's to answer: a ``BEGIN``
    inside the owned transaction is ignored with a warning, so the text stays in
    it; a ``COMMIT`` ends the owned transaction early, and what it committed
    stays committed if a later statement fails.

    A statement this provider's builders produced (#1687) runs as it was built,
    on the SQLAlchemy session those builders have always executed on; its
    values are bound in it. ``inserted_key`` needs nothing more here: the
    builder's statement returns the key (``RETURNING``).
    """
    from rey_lib.db._sqlalchemy import raw_dbapi_connection
    from rey_lib.db.database_query import StatementResult

    if not isinstance(sql_text, str):
        return _execute_built(conn, sql_text, params=params, limit=limit,
                              result_mode=result_mode, commit=commit, batch_size=batch_size)
    if batch_size is not None:
        raise UnsupportedDatabaseCapabilityError(
            "postgres_utils: batched execution takes a built statement; nothing was executed."
        )
    driver = None
    cursor = None
    began = False
    if commit:
        driver = raw_dbapi_connection(conn)
        if driver.info.transaction_status != _psycopg().pq.TransactionStatus.IDLE:
            raise DatabaseError(
                "postgres_utils: a commit was requested on a session that already holds "
                "a transaction; nothing was executed and that transaction is left as it was."
            )
    try:
        driver = driver or raw_dbapi_connection(conn)
        cursor = driver.cursor()
        if commit:
            # Issued as SQL because the session is AUTOCOMMIT: the driver sends
            # no BEGIN there, but PostgreSQL honours one sent as a statement.
            cursor.execute("BEGIN")
            began = True
        if isinstance(params, dict) and params:
            statement, bound = _bound_statement(conn, sql_text, params)
            cursor.execute(statement, bound)
        elif params:
            # Positional values, bound natively by psycopg against the text's own
            # placeholders, as a caller's cursor.execute did (#1692).
            cursor.execute(sql_text, list(params))
        else:
            cursor.execute(sql_text)
        collected: list[Any] = [_scalar(cursor)] if result_mode == "scalar_result" else []
        while result_mode == "dataset_result" and (_advanced(cursor) if collected else True):
            description = getattr(cursor, "description", None) or []
            columns = [str(column[0]) for column in description]
            values = (cursor.fetchall() if limit is None
                      else cursor.fetchmany(max(1, int(limit)))) if columns else []
            collected.append(StatementResult(
                columns=columns,
                rows=[dict(zip(columns, row)) for row in values],
                row_count=_affected(cursor),
                column_kinds=_column_kinds(description),
            ))
            if len(collected) >= _MAX_RESULT_SETS:
                # A collection bound, not an execution failure (#1664): the text has
                # executed; what lies beyond the ceiling is not collected, and the
                # last result collected says so.
                if _advanced(cursor):
                    collected[-1] = replace(collected[-1], collection_truncated=True)
                    _logger.warning(
                        "postgres_utils: results beyond %s from one execution were not "
                        "collected; the execution completed", _MAX_RESULT_SETS,
                    )
                break
        if began and driver.info.transaction_status == _psycopg().pq.TransactionStatus.INTRANS:
            # The text may have ended the transaction itself; only one still open
            # is committed, so no COMMIT is sent to a session holding none.
            cursor.execute("COMMIT")
        return collected
    except Exception as exc:
        # AUTOCOMMIT normally leaves no transaction to clear. The caller's
        # text may explicitly BEGIN one: recover only that failed transaction,
        # so the shared session remains usable without hiding the original error.
        # A transaction this call began is undone whatever its state.
        state = getattr(getattr(driver, "info", None), "transaction_status", None)
        status = _psycopg().pq.TransactionStatus
        if state is not None and (state == status.INERROR or (began and state == status.INTRANS)):
            try:
                driver.rollback()
            except Exception:  # noqa: BLE001 -- keep the original execution failure
                pass
        raise DatabaseError(
            f"postgres_utils: execution failed: {_reason(exc)}",
            cancelled=(getattr(exc, "cancelled", False)
                       or getattr(getattr(exc, "orig", exc), "sqlstate", None) == "57014"),
            display_message=(exc.display_message if isinstance(exc, DatabaseError)
                             else str(getattr(exc, "orig", exc))),
        ) from None
    finally:
        if cursor is not None and hasattr(cursor, "close"):
            cursor.close()


#: The ceiling on one execution's result sets, as the shared path has.
#:
#: DBAPI says ``nextset`` answers true or None. A driver answering true forever
#: would spin inside a request thread, and that is a broken driver rather than a
#: batch of that size.
_MAX_RESULT_SETS = 256


def split_statements(sql_text: str) -> list[str]:
    """The text's statements, in order, as PostgreSQL's own parser divides them (#1418).

    libpg_query through pglast -- the parser this package already uses for
    PostgreSQL definitions -- so a semicolon inside a literal, a dollar-quoted
    body or a comment divides nothing. Executes nothing.

    Raises:
        DatabaseError: If the text does not parse. Nothing has been executed; the
            message gives the position, never the text that failed (#1357).
    """
    from pglast import split  # noqa: PLC0415 -- the parser is loaded where it is used
    from pglast.parser import ParseError  # noqa: PLC0415

    try:
        return list(split(sql_text))
    except ParseError as exc:
        position = exc.args[1] + 1 if len(exc.args) > 1 and isinstance(exc.args[1], int) else None
        where = f" at position {position}" if position is not None else ""
        raise DatabaseError(
            f"The SQL could not be parsed (syntax error{where}); nothing was executed."
        ) from None


def _advanced(cursor: Any) -> bool:
    """Whether the cursor moved to another result set.

    A presence check, and no ``try``: a driver that *has* the method and fails
    while advancing has failed mid-batch, which is an execution error and not
    the end of the results. Swallowing it would report a truncated batch as a
    complete one.

    Psycopg 3 always has it, so the check never fires there. It is written this
    way because a cursor without it exposes one set, which is an answer, and a
    total function is worth more than an assumption about who is calling.
    """
    nextset = getattr(cursor, "nextset", None)
    return bool(nextset()) if callable(nextset) else False


def _affected(result: Any) -> int | None:
    """What the statement affected, or None where the driver said nothing real.

    -1 is DBAPI's "unknown", and a SELECT's rowcount is not a promise. Only a
    meaningful count crosses; the rest is reported as unknown.
    """
    count = getattr(result, "rowcount", None)
    try:
        count = int(count)
    except (TypeError, ValueError):
        return None
    return None if count < 0 else count


#: How much of a statement identifies it in a log. Enough to recognise which
#: query was running; not the whole text, which can be long and can carry
#: literals a caller inlined.
_STATEMENT_GLIMPSE = 160


def _statement_glimpse(sql_text: str) -> str:
    """One statement, shortened to what identifies it."""
    said = " ".join(str(sql_text or "").split())
    return said if len(said) <= _STATEMENT_GLIMPSE else f"{said[:_STATEMENT_GLIMPSE]}..."


def _bound_statement(conn: Any, sql_text: str,
                     params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The text with its ``:name`` binds compiled for this driver, and the values to bind.

    SQLAlchemy reads the binds (``::type`` casts are not binds) and writes them in
    the driver's own style; the values are adapted as this provider binds them.

    Raises:
        DatabaseError: If the text names a bind no value was given for. Nothing
            has been executed; the message names the binds, never a value.
    """
    from sqlalchemy import text

    from rey_lib.db._sqlalchemy import core_connection

    compiled = text(sql_text).compile(dialect=core_connection(conn).dialect)
    missing = sorted(set(compiled.params) - set(params))
    if missing:
        raise DatabaseError(f"postgres_utils: no value was given for bind(s) {missing}.")
    return compiled.string, _adapt_parameters(params)


def _execute_built(
    conn: Any, statement: Any, *, params: Any, limit: int | None, result_mode: str,
    commit: bool, batch_size: int | None = None,
) -> list[Any]:
    """Run a statement this provider's builders produced, on the session they always used.

    Its values are bound in it, or given by name beside it (a rendered routine
    call, #1689). It commits nothing: the transaction is the session's, as it
    was when the builder executed it itself (#1687).

    Raises:
        UnsupportedDatabaseCapabilityError: For positional parameters,
            scalar_result or commit; nothing was executed.
        DatabaseError: If the statement fails.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from rey_lib.db._sqlalchemy import core_connection
    from rey_lib.db.database_query import DatabaseQuery, StatementResult

    if batch_size is not None and not commit:
        # The bulk path's native batching (#1688): SQLAlchemy executemany, one
        # execute per batch of parameter rows, on the same session as before.
        try:
            session = core_connection(conn)
            for start in range(0, len(params), batch_size):
                operation = DatabaseQuery._current()
                if operation is not None:
                    operation._check_cancelled()
                session.execute(statement, params[start:start + batch_size])
        except SQLAlchemyError as exc:
            raise DatabaseError(
                f"postgres_utils: execution failed: {_reason(exc)}",
                cancelled=getattr(getattr(exc, "orig", exc), "sqlstate", None) == "57014",
                display_message=str(getattr(exc, "orig", exc)),
            ) from None
        return []
    if (params and not isinstance(params, dict)) or result_mode == "scalar_result" or commit:
        raise UnsupportedDatabaseCapabilityError(
            "postgres_utils: a built statement takes only named values and is executed "
            "without scalar_result or commit; nothing was executed."
        )
    try:
        session = core_connection(conn)
        result = session.execute(statement, params) if params else session.execute(statement)
        try:
            columns = ([str(name) for name in result.keys()]
                       if result.returns_rows and result_mode == "dataset_result" else [])
            values = (result.fetchall() if limit is None
                      else result.fetchmany(max(1, int(limit)))) if columns else []
            count = _affected(result)
        finally:
            result.close()
    except SQLAlchemyError as exc:
        raise DatabaseError(
            f"postgres_utils: execution failed: {_reason(exc)}",
            cancelled=getattr(getattr(exc, "orig", exc), "sqlstate", None) == "57014",
            display_message=(exc.display_message if isinstance(exc, DatabaseError)
                             else str(getattr(exc, "orig", exc))),
        ) from None
    if result_mode == "no_return":
        return []
    return [StatementResult(columns=columns, rows=[dict(zip(columns, row)) for row in values],
                            row_count=count)]


def _scalar(cursor: Any) -> Any:
    """The first row's single value as one result; refused when there is none or several."""
    from rey_lib.db.database_query import StatementResult

    description = getattr(cursor, "description", None) or []
    row = cursor.fetchone() if description else None
    if row is None:
        raise DatabaseError("postgres_utils: scalar_result expected a row but none was returned.")
    if len(row) > 1:
        raise DatabaseError(
            f"postgres_utils: scalar_result expected one value but {len(row)} were returned."
        )
    column = str(description[0][0])
    return StatementResult(columns=[column], rows=[{column: row[0]}],
                           row_count=_affected(cursor), column_kinds=_column_kinds(description))

# ---------------------------------------------------------------------------
# Bulk load
# ---------------------------------------------------------------------------


#: How many rows one bulk insert sends per execute. Chosen so that an ordinary
#: load -- every caller in the estate except the code index -- still travels in
#: one batch, while a six-figure load is handed over in pieces the server can
#: interleave other work between.
BULK_INSERT_BATCH_SIZE = 5000


def bulk_insert(
    conn: Any,
    schema: str,
    table: str,
    rows: list[dict[str, Any]],
    columns: list[str],
    batch_size: int = BULK_INSERT_BATCH_SIZE,
) -> tuple[Any, Any, int]:
    """Insert many rows into one table in as few round trips as the driver allows.

    Built here -- the statement, its parameter rows and the batch size -- and
    executed natively by the table through ``DatabaseQuery.run`` (#1688).

    The adapter's bulk contract, answered for PostgreSQL: the caller supplies
    the table and the column order, and this owns quoting, placeholders and
    batching. A caller that built its own multi-row statement would be a second
    implementation of a mechanism that already exists.

    **An empty string is inserted as an empty string.** The MySQL and SQL Server
    implementations map it to NULL, which they do for their own loading
    history; PostgreSQL distinguishes the two and so does this estate -- an
    empty ``owner`` means a symbol declared at top level, and turning it into
    NULL would both lose that and violate a NOT NULL column. Provider detail,
    decided in the provider.

    Sent in batches, not one statement and not one per row. It does not commit:
    the session is AUTOCOMMIT, as for every statement on it.

    **Why a batch size at all.** The estate stages roughly 95,000 rows in one
    indexing run, 86% of them reference edges. Handed over as a single
    execute, the whole set is materialized as one parameter block and pushed at
    the server in one uninterruptible burst; the database is on the same host
    as everything else here, so the rest of the estate waits on it. Batching
    bounds the memory a load holds and leaves the server able to answer other
    callers between batches. The default is generous enough that ordinary
    loads, which are far smaller, still travel in a single batch and behave
    exactly as they did.

    Args:
        conn: Open connection handle.
        schema: Target schema.
        table: Target table.
        rows: Row dicts. Keys must include every entry of ``columns``; anything
            else is ignored. An empty list inserts nothing and is not an error.
        columns: Column names defining the insert order.
        batch_size: How many rows travel per execute. Must be positive.

    Returns:
        How many rows were inserted.

    Raises:
        DatabaseError: If the schema or table is not a plain name, a column
            name cannot be a quoted identifier (see ``_validate_column_name``),
            or the insert fails.
    """
    if batch_size < 1:
        raise DatabaseError(
            f"bulk_insert: batch_size must be positive, got {batch_size}."
        )
    if not rows:
        _logger.debug("bulk_insert: no rows to insert into %s.%s", schema, table)
        return None, [], batch_size

    _validate_identifier(schema, "schema")
    _validate_identifier(table, "table")
    for name in columns:
        _validate_column_name(name)

    try:
        from sqlalchemy import column, insert, table as sql_table

        statement = insert(
            sql_table(table, *(column(name) for name in columns), schema=schema)
        )
        # Only the declared columns, in the declared order. A row carrying more
        # than it was asked for inserts what it was asked for.
        parameters = [{name: row[name] for name in columns} for row in rows]
        return statement, parameters, batch_size
    except KeyError as exc:
        raise DatabaseError(
            f"bulk_insert: a row for {schema}.{table} is missing column {exc}."
        ) from exc


def _bound_value(value: Any) -> Any:
    """A value as this provider binds it: a mapping or list travels as jsonb."""
    if isinstance(value, (dict, list)):
        from psycopg.types.json import Jsonb

        return Jsonb(value)
    return value


def _validated_target(schema: str, table: str, columns: Iterable[str]) -> None:
    """Refuse a schema, table or column name this provider will not address."""
    _validate_identifier(schema, "schema")
    _validate_identifier(table, "table")
    for name in columns:
        _validate_column_name(name)


def insert(conn: Any, schema: str, table: str, row: dict[str, Any]) -> tuple[Any, Any]:
    """Insert one row into a table with one primary-key column; that row's key value.

    Built here and executed by the table through ``DatabaseQuery.run``
    (#1687): the answer is the statement and its parameters.

    The provider's answer to the table insert contract: the primary key is read
    from the catalog through the SQLAlchemy inspector, and the row's value of it
    comes back from the insert itself (``RETURNING``). Values are bound by
    SQLAlchemy; a mapping or list is bound as jsonb. It does not commit.

    Raises:
        DatabaseError: If a name is not a plain identifier, the table has no
            single-column primary key, or the insert fails.
    """
    from rey_lib.db._sqlalchemy import inspect_primary_key
    from sqlalchemy import column, insert as sql_insert, table as sql_table
    from sqlalchemy.exc import SQLAlchemyError

    _validated_target(schema, table, row)
    try:
        key_columns = inspect_primary_key(conn, schema, table)
    except SQLAlchemyError as exc:
        raise DatabaseError(
            f"insert: could not read the primary key of {schema}.{table}: {_reason(exc)}"
        ) from None
    if len(key_columns) != 1:
        raise DatabaseError(
            f"insert: {schema}.{table} has {len(key_columns)} primary-key column(s); "
            "insert needs exactly one."
        )
    key = key_columns[0]
    target = sql_table(table, *(column(name) for name in dict.fromkeys([*row, key])), schema=schema)
    statement = (
        sql_insert(target)
        .values({name: _bound_value(value) for name, value in row.items()})
        .returning(target.c[key])
    )
    return statement, {}


def update(
    conn: Any, schema: str, table: str, values: dict[str, Any], criteria: dict[str, Any],
) -> tuple[Any, Any]:
    """Set ``values`` on the rows matching every ``criteria`` equality; the rows affected.

    Built here and executed by the table through ``DatabaseQuery.run``
    (#1687): the answer is the statement and its parameters.

    Values and criteria are bound by SQLAlchemy; a criterion of None matches
    NULL. It does not commit.

    Raises:
        DatabaseError: If a name is not a plain identifier or the update fails.
    """
    from sqlalchemy import column, table as sql_table, update as sql_update

    _validated_target(schema, table, [*values, *criteria])
    target = sql_table(
        table, *(column(name) for name in dict.fromkeys([*values, *criteria])), schema=schema,
    )
    statement = (
        sql_update(target)
        .where(*(target.c[name] == value for name, value in criteria.items()))
        .values({name: _bound_value(value) for name, value in values.items()})
    )
    return statement, {}


def delete(conn: Any, schema: str, table: str, criteria: dict[str, Any]) -> tuple[Any, Any]:
    """Remove the rows matching every ``criteria`` equality; the rows affected.

    Built here and executed by the table through ``DatabaseQuery.run``
    (#1687): the answer is the statement and its parameters.

    Criteria are bound by SQLAlchemy; a criterion of None matches NULL. It
    does not commit.

    Raises:
        DatabaseError: If a name is not a plain identifier or the delete fails.
    """
    from sqlalchemy import column, delete as sql_delete, table as sql_table

    _validated_target(schema, table, criteria)
    target = sql_table(table, *(column(name) for name in criteria), schema=schema)
    statement = sql_delete(target).where(
        *(target.c[name] == value for name, value in criteria.items())
    )
    return statement, {}


def get_table_columns(conn: Any, schema: str, table: str) -> list[str]:
    """Return one table's column names in ordinal order.

    The adapter's describe contract, answered for PostgreSQL. It asks the
    shared inspector for ONE table rather than for the schema: ``inspect_schema``
    builds every table's columns, primary key, foreign keys, indexes and unique
    constraints, which is a large amount of catalog work to answer a question
    about one table. ``metadata_get_columns`` is the same inspector the rest of
    the estate reads columns through, so this does not become a second source
    of truth about what a table holds.

    Args:
        conn: Open connection handle.
        schema: The table's schema.
        table: The table.

    Returns:
        Column names in ordinal order. An empty list means the table does not
        exist -- a table that does exist always has at least one column, so
        the empty list carries no other meaning.

    Raises:
        DatabaseError: If an identifier is not a plain name, or the catalog
            read fails.
    """
    _validate_identifier(schema, "schema")
    _validate_identifier(table, "table")

    from sqlalchemy.exc import NoSuchTableError

    from rey_lib.db._sqlalchemy import metadata_get_columns

    try:
        # The catalog argument only labels the rows that come back, and only
        # the names are wanted here -- reading the current database to fill a
        # field this discards would be a round trip for nothing.
        columns = metadata_get_columns(conn, "", schema, table)
    except NoSuchTableError:
        return []
    except Exception as exc:
        raise DatabaseError(
            f"get_table_columns failed for {schema}.{table}: {_reason(exc)}"
        ) from None

    return [str(item["name"]) for item in columns]


def _validate_identifier(name: str, label: str) -> None:
    """Refuse anything that is not a plain identifier.

    Args:
        name: The candidate.
        label: What it names, for the message.

    Raises:
        DatabaseError: If it is not word characters alone. Identifiers are
            composed into SQL text rather than bound, so this is the boundary
            that keeps them safe -- values are always bound and never
            interpolated.
    """
    if not re.fullmatch(r"\w+", name):
        raise DatabaseError(
            f"Invalid PostgreSQL identifier for {label}: '{name}'. "
            "Only alphanumeric characters and underscores are permitted."
        )


def _validate_column_name(name: str) -> None:
    """Refuse a column name PostgreSQL cannot represent as a quoted identifier.

    A column is named by the transform's projection -- ``Security Description``
    as readily as ``account`` -- and is ALWAYS written quoted, through
    ``quote_identifier`` in DDL and SQLAlchemy's quoting in an insert. So the
    plain-name pattern schema and table still take does not apply: any
    non-empty column name PostgreSQL can represent as a quoted identifier is
    accepted. What it cannot represent is an empty name (``""`` is a
    zero-length delimited identifier, which PostgreSQL refuses) and a NUL byte
    (which no PostgreSQL text can hold).

    Args:
        name: The candidate column name.

    Raises:
        DatabaseError: If it is empty or contains a NUL byte.
    """
    if not isinstance(name, str) or name == "":
        raise DatabaseError(
            f"Invalid PostgreSQL column name: {name!r}. A column needs a name."
        )
    if "\x00" in name:
        raise DatabaseError(
            f"Invalid PostgreSQL column name: {name!r}. "
            "A NUL byte cannot appear in a PostgreSQL identifier."
        )


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------


def is_truncation_error(exc: Exception) -> bool:
    """
    Return True when exc is a PostgreSQL string-data-right-truncation error.

    Parameters
    ----------
    exc : Exception
        Exception from a prior execute call.

    Returns
    -------
    bool
        True if the exception is SQLSTATE 22001.
    """
    original = getattr(exc, "orig", exc)
    pgcode = getattr(original, "pgcode", None) or getattr(
        getattr(original, "pgerror", None), "pgcode", None
    )
    return pgcode == _TRUNCATION_SQLSTATE


# ---------------------------------------------------------------------------
# DDL exporter provider interface
# ---------------------------------------------------------------------------


def get_current_database(conn: Any) -> str:
    """Return the connected PostgreSQL database name."""
    from rey_lib.db._sqlalchemy import core_connection
    from sqlalchemy import text

    value = core_connection(conn).execute(text("SELECT current_database()")).scalar()
    return str(value) if value else "postgres"


#: The kinds the primary-objects statement lists, and the kinds the tables statement and its
#: per-table statements list: by the word a row states for its kind (#3040).
_PRIMARY_KINDS = frozenset(
    {"schemas", "types", "sequences", "views", "functions", "procedures", "triggers"})
_TABLE_KINDS = frozenset({"tables", "indexes", "constraints"})

#: The kinds that hang on a relation, one statement for the shape, in listing order.
_ATTACHED_KINDS = ("rules", "policies", "extended_statistics")

#: The kinds a schema holds that are no relation, one statement for the shape (#3040).
_SCHEMA_KINDS = (
    "collations", "conversions", "text_search_configurations", "text_search_dictionaries",
    "text_search_parsers", "text_search_templates", "aggregates",
    "languages", "access_methods", "event_triggers",
)

def _asks(wanted: frozenset[str] | None, kinds: Iterable[str]) -> bool:
    """Whether an inventory asked for these kinds wants any of them; every kind if it asked
    for none in particular."""
    return wanted is None or any(kind in wanted for kind in kinds)


def list_database_objects(
    conn: Any, database: str | None = None, kinds: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Return PostgreSQL objects and dependencies for DDL export.

    Tables are enumerated from the catalog (``pg_class``). Their supporting
    objects -- indexes and constraints -- are then discovered from the catalog
    for each listed table, so a supporting object can only ever depend on a
    table that was itself listed. Other primary objects (schemas, types,
    sequences, views, functions, procedures, triggers) are listed separately;
    those requiring an oid for DDL generation are read from the catalog. The kinds of
    #3040 follow, one statement for each shape the catalog holds them in: a relation of its
    own (materialized views), an object attached to a relation (rules, policies, extended
    statistics), and an object of the database (extensions).

    ``kinds`` asks only for those kinds, by the word a row states, and runs only the
    statements they need: the one shared way to a targeted lookup. None asks for every kind.
    """
    db_name = database or get_current_database(conn)
    wanted = None if kinds is None else frozenset(str(kind) for kind in kinds)
    objects: list[dict[str, Any]] = []
    if _asks(wanted, _PRIMARY_KINDS):
        objects.extend(_list_primary_objects(conn, db_name))
    if _asks(wanted, _TABLE_KINDS):
        tables = _list_tables(conn, db_name)
        objects.extend(tables)
        for table in tables:
            schema = str(table["schema"])
            name = str(table["name"])
            if _asks(wanted, ("indexes",)):
                objects.extend(_list_table_indexes(conn, db_name, schema, name))
            if _asks(wanted, ("constraints",)):
                objects.extend(_list_table_constraints(conn, db_name, schema, name))
    if _asks(wanted, ("materialized_views",)):
        objects.extend(_list_materialized_views(conn, db_name))
    attached = [kind for kind in _ATTACHED_KINDS if _asks(wanted, (kind,))]
    if attached:
        objects.extend(_list_attached_objects(conn, db_name, attached))
    if _asks(wanted, ("extensions",)):
        objects.extend(_list_extensions(conn, db_name))
    scoped = [kind for kind in _SCHEMA_KINDS if _asks(wanted, (kind,))]
    if scoped:
        objects.extend(_list_schema_objects(conn, db_name, scoped))
    if wanted is None:
        return objects
    return [one for one in objects if one["object_type"] in wanted]


#: The kinds PostgreSQL gives a definition for that their database object composes from what the
#: catalogue states of it (a table from its columns, a sequence from its bounds), besides the
#: kinds the catalogue gives a definition for itself (``_NATIVE_DEFINITIONS``).
_COMPOSED_DEFINITIONS: frozenset[str] = frozenset({
    "schemas", "tables", "views", "sequences", "types", "triggers", "indexes",
    "primary_keys", "foreign_keys", "constraints", "procedures", "functions",
})


def object_capabilities(conn: Any) -> dict[str, frozenset[str]]:
    """What PostgreSQL does with each kind of object: the one statement of it (#3040).

    ``inventory`` is the kinds of the statements its inventory runs, by the word a row states, so
    a kind that is not there is one it does not list, and is unsupported where it would
    otherwise read as an object that is not there. ``definition`` is the kinds a definition is
    given for, composed or stated by the catalogue. ``create`` and ``drop`` are the kinds a
    database object creates and drops by this provider's own statement. The connection is not
    consulted: what a provider states does not depend on the database.
    """
    by_operation = {
        "inventory": frozenset({
            *_PRIMARY_KINDS, *_TABLE_KINDS, "materialized_views", *_ATTACHED_KINDS,
            "extensions", *_SCHEMA_KINDS,
            # the keys are the constraints a table states them as, claimed by their own partition
            "primary_keys", "foreign_keys",
        }),
        "definition": _COMPOSED_DEFINITIONS | frozenset(_NATIVE_DEFINITIONS),
        "create": frozenset({"tables"}),
        "drop": frozenset({"tables"}),
    }
    return {
        kind: frozenset(operation for operation, kinds in by_operation.items() if kind in kinds)
        for kind in frozenset().union(*by_operation.values())
    }


def _list_materialized_views(conn: Any, db_name: str) -> list[dict[str, Any]]:
    """Return the materialized views from the catalog: each a relation of its own.

    Not in ``information_schema.views``, which lists no materialized view; each depends on
    the relations its rewrite rule reads, as a view does.
    """
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT n.nspname, c.relname, c.oid
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'm'
                AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                AND n.nspname NOT LIKE 'pg_toast%'
                AND n.nspname NOT LIKE 'pg_temp%'
            ORDER BY n.nspname, c.relname
            """
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    return [
        {
            "database": db_name,
            "object_type": "materialized_views",
            "schema": str(schema_name),
            "name": str(view_name),
            "object_oid": int(view_oid),
            "dependencies": _postgres_dependencies(
                conn, object_type="materialized_views", schema=str(schema_name),
                name=str(view_name), object_oid=int(view_oid),
            ),
        }
        for schema_name, view_name, view_oid in rows
    ]


def _list_attached_objects(
    conn: Any, db_name: str, kinds: list[str],
) -> list[dict[str, Any]]:
    """Return the objects that hang on a relation, for the kinds asked: one statement.

    A rule and a policy are named within their relation; extended statistics are named in a
    schema of their own, which need not be the relation's. Each depends on the relation it
    hangs on, by what that relation is listed as. A view's own rule, the one that makes it a
    view, is not a rule of its own, and nothing hangs on a partition: its parent states it.
    """
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            WITH attached AS (
                SELECT 'rules'::text AS object_type, tn.nspname AS schema_name,
                       r.rulename::text AS object_name, tn.nspname AS table_schema,
                       c.relname AS table_name
                FROM pg_rewrite r
                JOIN pg_class c ON c.oid = r.ev_class
                JOIN pg_namespace tn ON tn.oid = c.relnamespace
                WHERE r.rulename <> '_RETURN'
                    AND c.relkind IN ('r', 'p', 'v')
                    AND NOT c.relispartition
                    AND tn.nspname !~ '^(pg_catalog|information_schema|pg_toast|pg_temp)'
                UNION ALL
                SELECT 'policies'::text, tn.nspname, p.polname::text, tn.nspname,
                       c.relname
                FROM pg_policy p
                JOIN pg_class c ON c.oid = p.polrelid
                JOIN pg_namespace tn ON tn.oid = c.relnamespace
                WHERE c.relkind = ANY (ARRAY['r', 'p'])
                    AND NOT c.relispartition
                    AND tn.nspname !~ '^(pg_catalog|information_schema|pg_toast|pg_temp)'
                UNION ALL
                SELECT 'extended_statistics'::text, sn.nspname, s.stxname::text, tn.nspname,
                       c.relname
                FROM pg_statistic_ext s
                JOIN pg_namespace sn ON sn.oid = s.stxnamespace
                JOIN pg_class c ON c.oid = s.stxrelid
                JOIN pg_namespace tn ON tn.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p', 'm')
                    AND NOT c.relispartition
                    AND tn.nspname !~ '^(pg_catalog|information_schema|pg_toast|pg_temp)'
                    AND sn.nspname !~ '^(pg_catalog|information_schema|pg_toast|pg_temp)'
            )
            SELECT object_type, schema_name, object_name, table_schema, table_name
            FROM attached
            WHERE object_type = ANY(%s)
            ORDER BY object_type, schema_name, table_name, object_name
            """,
            [list(kinds)],
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    objects: list[dict[str, Any]] = []
    for object_type, schema_name, object_name, table_schema, table_name in rows:
        objects.append(
            {
                "database": db_name,
                "object_type": str(object_type),
                "schema": str(schema_name),
                "name": str(object_name),
                # A rule or policy is named within its relation (its identity); a statistics
                # object is not, and depends on the relation without being named in it.
                **({"table": str(table_name)} if object_type != "extended_statistics" else {}),
                "object_oid": None,
                "dependencies": _postgres_dependencies(
                    conn, object_type=str(object_type), schema=str(schema_name),
                    name=str(object_name), object_oid=None, table=str(table_name),
                ),
            }
        )
    return objects


def _list_extensions(conn: Any, db_name: str) -> list[dict[str, Any]]:
    """Return the extensions the database has installed: objects of the database.

    An extension is named within its database, not in a schema, so its row states the parts
    of its identity. What it depends on is what the catalogue records for it: the schema it is
    installed in, where that schema is one that is exported (the system's own is not).
    """
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT e.extname
            FROM pg_extension e
            ORDER BY e.extname
            """
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    return [
        {
            "database": db_name,
            "object_type": "extensions",
            "name": str(extension),
            "identity": {"scope": "catalog", "catalog": db_name, "name": str(extension)},
            "object_oid": None,
            "dependencies": _postgres_dependencies(
                conn, object_type="extensions", schema="", name=str(extension),
                object_oid=None,
            ),
        }
        for (extension,) in rows
    ]


def _list_schema_objects(
    conn: Any, db_name: str, kinds: Iterable[str],
) -> list[dict[str, Any]]:
    """Return the objects a schema holds that are no relation, and the database's own.

    Collations, conversions, text search objects and aggregates a schema holds, and the
    languages, access methods and event triggers the database holds. One statement for the
    shape: each is named by its schema and its name (an aggregate, as a function, by its
    identity arguments as well; an object of the database by its name alone, so its row
    states the parts of its identity). What each depends on is what the catalogue records for
    it, asked of one object at a time. What an extension owns is the extension's to create, so
    it is not listed.
    """
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            WITH shape AS (
                SELECT 'collations'::text AS object_type, 'pg_collation'::regclass AS class_oid,
                       c.oid AS object_oid, n.nspname::text AS schema_name,
                       c.collname::text AS object_name, NULL::text AS signature,
                       NULL::text AS scope
                FROM pg_collation c
                JOIN pg_namespace n ON n.oid = c.collnamespace
                UNION ALL
                SELECT 'conversions', 'pg_conversion'::regclass, c.oid, n.nspname, c.conname, NULL, NULL
                FROM pg_conversion c
                JOIN pg_namespace n ON n.oid = c.connamespace
                UNION ALL
                SELECT 'text_search_configurations', 'pg_ts_config'::regclass, c.oid,
                       n.nspname, c.cfgname, NULL, NULL
                FROM pg_ts_config c
                JOIN pg_namespace n ON n.oid = c.cfgnamespace
                UNION ALL
                SELECT 'text_search_dictionaries', 'pg_ts_dict'::regclass, c.oid,
                       n.nspname, c.dictname, NULL, NULL
                FROM pg_ts_dict c
                JOIN pg_namespace n ON n.oid = c.dictnamespace
                UNION ALL
                SELECT 'text_search_parsers', 'pg_ts_parser'::regclass, c.oid,
                       n.nspname, c.prsname, NULL, NULL
                FROM pg_ts_parser c
                JOIN pg_namespace n ON n.oid = c.prsnamespace
                UNION ALL
                SELECT 'text_search_templates', 'pg_ts_template'::regclass, c.oid,
                       n.nspname, c.tmplname, NULL, NULL
                FROM pg_ts_template c
                JOIN pg_namespace n ON n.oid = c.tmplnamespace
                UNION ALL
                SELECT 'aggregates', 'pg_proc'::regclass, p.oid, n.nspname, p.proname,
                       pg_get_function_identity_arguments(p.oid), NULL
                FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE p.prokind = 'a'
                UNION ALL
                -- What the server defines is numbered below the first oid a user's object
                -- can have; the rest are the database's.
                SELECT 'languages', 'pg_language'::regclass, l.oid, NULL, l.lanname::text,
                       NULL, NULL
                FROM pg_language l
                WHERE l.oid >= 16384
                UNION ALL
                SELECT 'access_methods', 'pg_am'::regclass, a.oid, NULL, a.amname::text,
                       NULL, NULL
                FROM pg_am a
                WHERE a.oid >= 16384
                UNION ALL
                SELECT 'event_triggers', 'pg_event_trigger'::regclass, t.oid, NULL,
                       t.evtname::text, NULL, 'catalog'
                FROM pg_event_trigger t
            )
            SELECT s.object_type, s.schema_name, s.object_name, s.signature, s.scope
            FROM shape s
            WHERE s.object_type = ANY(%s)
                AND (s.schema_name IS NULL
                     OR s.schema_name !~ '^(pg_catalog|information_schema|pg_toast|pg_temp)')
                AND NOT EXISTS (
                    SELECT e.objid
                    FROM pg_depend e
                    WHERE e.classid = s.class_oid AND e.objid = s.object_oid
                        AND e.deptype = 'e'
                )
            ORDER BY s.object_type, s.schema_name, s.object_name
            """,
            [list(kinds)],
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    objects: list[dict[str, Any]] = []
    for object_type, schema_name, object_name, signature, scope in rows:
        objects.append(
            {
                "database": db_name,
                "object_type": str(object_type),
                # An object of a schema is named within it; an object of the database states
                # the parts of its identity, as an extension does.
                **({"schema": str(schema_name)} if schema_name is not None else {"identity": {
                    "catalog": db_name, "name": str(object_name),
                    **({"scope": str(scope)} if scope else {})}}),
                "name": str(object_name),
                # A routine's identity arguments, with its schema and name, are its identity.
                **({"signature": str(signature)} if signature is not None else {}),
                "object_oid": None,
                "dependencies": _postgres_dependencies(
                    conn, object_type=str(object_type),
                    schema=str(schema_name) if schema_name is not None else "",
                    name=str(object_name), object_oid=None,
                    signature=str(signature) if signature is not None else "",
                ),
            }
        )
    return objects


def _list_tables(conn: Any, db_name: str) -> list[dict[str, Any]]:
    """Return base tables from the catalog, keyed for DDL export.

    Read from ``pg_class`` rather than ``information_schema.tables`` so tables
    are listed regardless of the connecting role's privileges; the standard
    view is privilege-filtered and hides tables the role does not own or hold
    a grant on.
    """
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT n.nspname, c.relname
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p')
                AND NOT c.relispartition
                AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                AND n.nspname NOT LIKE 'pg_toast%'
                AND n.nspname NOT LIKE 'pg_temp%'
            ORDER BY n.nspname, c.relname
            """
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    return [
        {
            "database": db_name,
            "object_type": "tables",
            "schema": str(schema_name),
            "name": str(table_name),
            "object_oid": None,
            "dependencies": _postgres_dependencies(
                conn, object_type="tables", schema=str(schema_name),
                name=str(table_name), object_oid=None,
            ),
        }
        for schema_name, table_name in rows
    ]


def _list_table_indexes(
    conn: Any, db_name: str, schema: str, table: str
) -> list[dict[str, Any]]:
    """Return one table's indexes from the catalog, each with the dependencies it records."""
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT i.schemaname, i.indexname, c.oid
            FROM pg_indexes i
            JOIN pg_class c ON c.relname = i.indexname
            JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = i.schemaname
            JOIN pg_index x ON x.indexrelid = c.oid
            -- A primary key's or unique constraint's backing index is that
            -- constraint, listed as such; it is not exported as an index of its
            -- own (backlog 695).
            WHERE i.schemaname = %s AND i.tablename = %s AND NOT x.indisprimary
                AND NOT EXISTS (
                    SELECT 1 FROM pg_constraint k WHERE k.conindid = c.oid AND k.contype = 'u'
                )
            ORDER BY i.indexname
            """,
            [schema, table],
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    return [
        {
            "database": db_name,
            "object_type": "indexes",
            "schema": str(schema_name),
            "name": str(index_name),
            "table": str(table),
            "object_oid": int(index_oid) if index_oid is not None else None,
            "dependencies": _postgres_dependencies(
                conn, object_type="indexes", schema=str(schema_name), name=str(index_name),
                object_oid=None,
            ),
        }
        for schema_name, index_name, index_oid in rows
    ]


def _list_table_constraints(
    conn: Any, db_name: str, schema: str, table: str
) -> list[dict[str, Any]]:
    """Return one table's constraints from the catalog, each with the dependencies it records.

    A constraint trigger is not one of them: its trigger row is its one definition.
    """
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT n.nspname, con.conname, con.contype
            FROM pg_constraint con
            JOIN pg_class c ON c.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s AND con.contype <> 't'
            ORDER BY con.conname
            """,
            [schema, table],
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    return [
        {
            "database": db_name,
            "object_type": "constraints",
            "schema": str(schema_name),
            "name": str(constraint_name),
            "table": str(table),
            "kind": _CONSTRAINT_KIND.get(str(contype), str(contype)),
            "object_oid": None,
            "dependencies": _postgres_dependencies(
                conn, object_type="constraints", schema=str(schema_name),
                name=str(constraint_name), object_oid=None, table=str(table),
            ),
        }
        for schema_name, constraint_name, contype in rows
    ]


def _list_primary_objects(conn: Any, db_name: str) -> list[dict[str, Any]]:
    """Return non-table primary objects with discoverable dependencies.

    Covers schemas, types, sequences, views, functions, procedures, and
    triggers. Objects whose DDL is generated from a catalog oid (functions,
    procedures, triggers) and enum/domain types (which have no
    information_schema view) are read from the catalog.
    """
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            WITH base AS (
                SELECT 'schemas'::text AS object_type, n.nspname AS schema_name, n.nspname AS object_name, NULL::oid AS object_oid
                FROM pg_namespace n
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                    AND n.nspname NOT LIKE 'pg_toast%'
                    AND n.nspname NOT LIKE 'pg_temp%'
                UNION ALL
                SELECT 'types'::text, n.nspname, t.typname, t.oid
                FROM pg_type t
                JOIN pg_namespace n ON n.oid = t.typnamespace
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                    AND t.typtype IN ('e', 'd')
                UNION ALL
                -- Schema and plain name: a sequence's identity (backlog 695).
                -- From pg_class, not information_schema.sequences, which shows
                -- only what the reading role owns or holds privileges on, so a
                -- listing would depend on who reads it (backlog 760).
                -- An identity column's sequence (deptype 'i') is created by
                -- its column's GENERATED ... AS IDENTITY, which the table
                -- states, so it is not a sequence of its own (backlog 911).
                -- A serial's sequence ('a') is: the column's default names it.
                SELECT 'sequences'::text, n.nspname, c.relname, NULL::oid
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind = 'S'
                    AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                    AND NOT EXISTS (
                        SELECT 1 FROM pg_depend d
                        WHERE d.classid = 'pg_class'::regclass
                            AND d.objid = c.oid
                            AND d.deptype = 'i'
                    )
                UNION ALL
                SELECT 'views'::text, v.table_schema, v.table_name, c.oid
                FROM information_schema.views v
                JOIN pg_class c ON c.relname = v.table_name
                JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = v.table_schema
                WHERE v.table_schema NOT IN ('pg_catalog', 'information_schema')
                UNION ALL
                SELECT
                    CASE WHEN p.prokind = 'p' THEN 'procedures' ELSE 'functions' END AS object_type,
                    n.nspname,
                    p.proname AS object_name,
                    p.oid
                FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                    AND p.prokind IN ('f', 'p')
                UNION ALL
                -- From pg_trigger, not information_schema.triggers, for the
                -- same reason as sequences (backlog 760). One row per trigger;
                -- its table is read below, because a trigger name is unique
                -- only within its table (backlog 695).
                SELECT 'triggers'::text, n.nspname, tr.tgname, tr.oid
                FROM pg_trigger tr
                JOIN pg_class c ON c.oid = tr.tgrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                    AND NOT tr.tgisinternal
            )
            SELECT object_type, schema_name, object_name, object_oid,
                   CASE WHEN object_type IN ('functions', 'procedures')
                        THEN pg_get_function_identity_arguments(object_oid)
                   END AS signature,
                   CASE WHEN object_type = 'triggers'
                        THEN (SELECT c.relname FROM pg_trigger tr
                              JOIN pg_class c ON c.oid = tr.tgrelid
                              WHERE tr.oid = object_oid)
                   END AS table_name
            FROM base
            ORDER BY object_type, schema_name, object_name
            """
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    objects: list[dict[str, Any]] = []
    for object_type, schema_name, object_name, object_oid, signature, table_name in rows:
        oid = int(object_oid) if object_oid is not None else None
        dependencies = _postgres_dependencies(
            conn,
            object_type=str(object_type),
            schema=str(schema_name),
            name=str(object_name),
            object_oid=oid,
        )
        objects.append(
            {
                "database": db_name,
                "object_type": str(object_type),
                "schema": str(schema_name),
                "name": str(object_name),
                "object_oid": oid,
                # A routine's identity arguments: with schema and name, its
                # Rey identity (DatabaseRoutineIdentity), so an overload is
                # addressed without the provider's oid (backlog 695).
                "signature": str(signature) if signature is not None else "",
                # A trigger's table: with schema and name, its identity (695).
                **({"table": str(table_name)} if table_name is not None else {}),
                "dependencies": dependencies,
            }
        )
    return objects


_ROUTINE_PROKIND: dict[str, str] = {"procedure": "p", "function": "f"}


def list_routines(
    conn: Any,
    catalog: str,
    schema: str | None,
    kind: str,
) -> list[dict[str, Any]]:
    """Return one routine kind from the catalog, with its identity arguments.

    Read from ``pg_proc`` so overloaded routines are listed once each, and
    carry ``pg_get_function_identity_arguments`` as the signature. That is the
    argument list PostgreSQL itself uses to name one routine among its
    overloads, so a routine is addressable later without an oid.
    """
    prokind = _ROUTINE_PROKIND.get(kind)
    if prokind is None:
        raise DatabaseError(f"postgres_utils: unsupported routine kind '{kind}'.")

    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            -- The parameters (backlog 747): the catalog arrays
            -- _routine_parameters decodes, so there is one decoder, and each
            -- defaulted parameter's expression by ordinal over the full
            -- argument list. pg_get_function_arg_default, not
            -- information_schema.parameters, which shows a default only to the
            -- owner's role. Whether a default exists is pronargdefaults',
            -- never inferred from an absent expression.
            WITH arg_types AS (
                SELECT p.oid,
                       array_agg(format_type(t.t, NULL) ORDER BY t.ord) AS types
                FROM pg_proc p
                CROSS JOIN LATERAL unnest(COALESCE(p.proallargtypes, p.proargtypes::oid[]))
                     WITH ORDINALITY AS t(t, ord)
                WHERE p.prokind = %s
                GROUP BY p.oid
            ), arg_defaults AS (
                SELECT p.oid,
                       json_object_agg(t.ord, d.expression) AS by_ordinal
                FROM pg_proc p
                CROSS JOIN LATERAL generate_series(
                         1, COALESCE(array_length(p.proallargtypes, 1), p.pronargs::int)
                     ) AS t(ord)
                CROSS JOIN LATERAL pg_get_function_arg_default(p.oid, t.ord) AS d(expression)
                WHERE p.prokind = %s
                    AND p.pronargdefaults > 0
                    AND d.expression IS NOT NULL
                GROUP BY p.oid
            )
            SELECT n.nspname,
                   p.proname,
                   pg_get_function_identity_arguments(p.oid),
                   -- The qualified name as PostgreSQL itself writes it, so a
                   -- mixed-case or otherwise quoted name is quoted correctly
                   -- without anything here deciding when quoting is needed.
                   format('%%I.%%I', n.nspname, p.proname),
                   p.proretset,
                   -- The two ways this dialect writes an argument list, and
                   -- the two facts that decide between them. The query knows
                   -- the catalog; the choice is made where it can be tested.
                   call.positional,
                   call.named,
                   call.all_named,
                   call.has_variadic,
                   arg_types.types,
                   p.proargnames,
                   p.proargmodes::text[],
                   p.pronargdefaults,
                   arg_defaults.by_ordinal
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            LEFT JOIN arg_types ON arg_types.oid = p.oid
            LEFT JOIN arg_defaults ON arg_defaults.oid = p.oid
            LEFT JOIN LATERAL (
                SELECT
                    bool_or(a.amode = 'v') AS has_variadic,
                    bool_and(a.aname IS NOT NULL AND a.aname <> '') AS all_named,
                    -- Cast per argument either way: the type is what names one
                    -- overload rather than resolving to whichever shares the
                    -- name, and what stops a call rendering as a zero-argument
                    -- namesake.
                    string_agg('NULL::' || format_type(a.atype, NULL),
                               ', ' ORDER BY a.ord) AS positional,
                    string_agg(quote_ident(COALESCE(a.aname, ''))
                               || ' => NULL::' || format_type(a.atype, NULL),
                               ', ' ORDER BY a.ord) AS named
                FROM (
                    -- proargmodes indexes proallargtypes, not proargtypes, and
                    -- both are null exactly when every argument is a plain IN.
                    -- Coalescing both is what lets a routine with an INOUT
                    -- output -- the ordinary shape here -- render at all.
                    SELECT t.ord,
                           t.oid AS atype,
                           COALESCE((p.proargmodes)[t.ord], 'i') AS amode,
                           (p.proargnames)[t.ord] AS aname
                    FROM unnest(COALESCE(p.proallargtypes, p.proargtypes::oid[]))
                         WITH ORDINALITY AS t(oid, ord)
                ) a
                -- What a call carries. A function's OUT and TABLE arguments
                -- are its result, not its call. A procedure's OUT arguments
                -- are part of its call and are written NULL, which is
                -- accepted because they are not evaluated.
                WHERE a.amode <> 't'
                    AND (p.prokind = 'p' OR a.amode <> 'o')
            ) call ON true
            WHERE p.prokind = %s
                AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                AND (%s::text IS NULL OR n.nspname = %s::text)
            ORDER BY n.nspname, p.proname
            """,
            [prokind, prokind, prokind, schema, schema],
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    listed: list[dict[str, str]] = []
    for (
        schema_name, routine_name, signature, qualified, returns_set,
        positional, named, all_named, has_variadic,
        arg_types, arg_names, arg_modes, n_defaults, defaults,
    ) in rows:
        routine = {
            "schema": str(schema_name),
            "name": str(routine_name),
            "signature": str(signature or ""),
            "parameters": _listed_parameters(
                _routine_parameters(arg_types, arg_names, arg_modes, n_defaults),
                defaults or {},
            ),
            # Whether a call answers with rows (backlog 822): the routine's own
            # return characteristic, so its invocation shape is not configured.
            "returns_rows": bool(returns_set),
        }
        rendered = _routine_invocation(
            kind=kind,
            qualified=str(qualified),
            returns_set=bool(returns_set),
            positional=positional,
            named=named,
            all_named=all_named,
            has_variadic=has_variadic,
        )
        if rendered:
            routine["invocation"] = rendered
        listed.append(routine)
    return listed


def _listed_parameters(
    decoded: list[dict[str, Any]],
    defaults: dict[str, Any],
) -> list[dict[str, Any]]:
    """The decoded parameters in the routine listing's vocabulary (backlog 747).

    ``has_default`` is the decoder's, from ``pronargdefaults``; ``default`` is
    the expression ``pg_get_function_arg_default`` gave, else None.
    """
    return [
        {
            "name": one["member_name"],
            "ordinal": one["ordinal"],
            "type": one["data_type"],
            "mode": one["member_mode"],
            "has_default": one["has_default"],
            "default": defaults.get(str(one["ordinal"])),
        }
        for one in decoded
    ]


def _routine_invocation(
    *,
    kind: str,
    qualified: str,
    returns_set: bool,
    positional: str | None,
    named: str | None,
    all_named: bool | None,
    has_variadic: bool | None,
) -> str:
    """One routine's call, or nothing for the one shape left unrendered.

    Rendered from the catalog rather than from the signature string. The
    signature is one piece of text -- ``p_amount numeric(10,2), p_tags text[]``
    -- and recovering arguments from it means splitting on commas that also
    appear inside types. The arguments arrive already separate, so nothing here
    splits anything.

    **Named notation where every carried argument has a name.** That is how
    calls are already written in this module: ``render_call`` states the
    reason, and it holds for a template just as much -- a name says what to
    fill in, and order stops being load-bearing. Positional is the fallback for
    a routine whose arguments are unnamed, and both cast every argument, which
    is what names one overload rather than whichever shares the name and what
    stops a call rendering as a zero-argument namesake.

    **Nothing is rendered for a routine with a VARIADIC argument**: named
    notation does not accept one, and its keyword form is a second convention
    rather than a variation of this one. That routine carries no statement and
    keeps the refusal, which is an ordinary answer and not a gap.

    The shape comes from the catalog because a listed routine has no
    declaration to take it from: a procedure is CALLed, a set-returning function
    is selected from, and a scalar function is selected.

    Args:
        kind: The routine kind being listed.
        qualified: The routine's name, already quoted as this dialect quotes it.
        returns_set: Whether the routine returns a set.
        positional: The argument list written positionally.
        named: The same arguments written by name.
        all_named: Whether every carried argument has a name. Null for a
            routine carrying none, where the two forms are the same empty list.
        has_variadic: Whether any carried argument is VARIADIC. Null likewise.

    Returns:
        The statement that calls the routine, or empty where none is rendered.
    """
    if has_variadic:
        return ""
    if _ROUTINE_PROKIND[kind] == "p":
        shape = InvocationShape.PROCEDURE
    else:
        shape = (
            InvocationShape.ROW_FUNCTION if returns_set
            else InvocationShape.SCALAR_FUNCTION
        )
    # ``all_named`` is null for a routine with no arguments at all, which is
    # not an unnamed one: both forms are the same empty list, so either serves.
    arguments = positional if all_named is False else named
    return _STATEMENT[shape].format(
        routine=qualified, arguments=str(arguments or ""),
    ) + ";"


def get_routine_definition(
    conn: Any,
    catalog: str,
    schema: str,
    name: str,
    signature: str,
    kind: str,
) -> str:
    """Return one routine's definition, resolved by schema, name and signature.

    The oid is resolved here rather than carried by the caller, so an overloaded
    routine is addressed by the same provider-neutral identity the listing
    returned and no provider handle leaves this module.
    """
    prokind = _ROUTINE_PROKIND.get(kind)
    if prokind is None:
        raise DatabaseError(f"postgres_utils: unsupported routine kind '{kind}'.")

    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT pg_get_functiondef(p.oid)
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = %s
                AND p.proname = %s
                AND pg_get_function_identity_arguments(p.oid) = %s
                AND p.prokind = %s
            """,
            [schema, name, signature, prokind],
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()

    if not rows:
        raise DatabaseError(
            f"postgres_utils: {kind} not found: {schema}.{name}({signature})"
        )
    if len(rows) > 1:
        raise DatabaseError(
            f"postgres_utils: {kind} identity is ambiguous: "
            f"{schema}.{name}({signature})"
        )
    return str(rows[0][0]).rstrip() + ";"


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _adapt_parameters(params: dict[str, Any],
                      declared: dict[str, str] | None = None) -> dict[str, Any]:
    """
    Return a copy of params in types a stored routine can actually be matched on.

    Two rules, both about what the DRIVER would otherwise send.

    dict and list become JSON TEXT. A jsonb parameter is handed over as text
    rather than as the Python value, so the driver never adapts it. Under
    Psycopg 3 a list would otherwise be sent as a PostgreSQL *array* and a dict
    refused outright. The one exception is a list for a parameter the routine
    DECLARES as an array (``declared`` gives its type, e.g. ``bigint[]``): it is
    left a list, which is exactly the array the driver sends for it (#1982).

    float becomes Decimal. Psycopg sends a Python float as ``double
    precision``, and PostgreSQL resolves a routine call using IMPLICIT casts
    only -- ``float8 -> numeric`` is an ASSIGNMENT cast, so a numeric parameter
    given a float makes the routine unresolvable and the call fails with
    "procedure ... does not exist" naming types that look perfectly reasonable.
    Going the other way is safe: ``numeric -> float8`` IS implicit, so a
    routine that genuinely takes a float still resolves.

    Non-finite floats are passed through untouched. NaN and infinity are not
    what this rule is for, and converting them would decide a question about
    numeric's own limits that no caller has asked.
    """
    result: dict[str, Any] = {}
    for k, v in params.items():
        if isinstance(v, list) and str((declared or {}).get(k, "")).endswith("[]"):
            result[k] = list(v)
        elif isinstance(v, (dict, list)):
            result[k] = json.dumps(v)
        elif isinstance(v, float) and math.isfinite(v):
            # str() first: Decimal(float) would carry the binary
            # representation's full error, Decimal(str(0.1)) is Decimal('0.1').
            result[k] = Decimal(str(v))
        else:
            result[k] = v
    return result


def inspect_database_references(
    conn: Any,
    schema: str | None = None,
) -> dict[str, Any]:
    """Everything the database index needs about one PostgreSQL database.

    One capability rather than a menu of getters. A caller receives normalized
    objects, members and reference *observations*; it never learns whether a
    fact came from the catalog, from ``pg_depend``, from ``pg_trigger`` or from
    a parse tree. That is what keeps the index provider-independent.

    Three rules govern the composition, and all three exist to stop catalog
    metadata overstating or understating what is known:

    **The catalog never weakens an analyzer fact.** ``pg_depend`` says a routine
    *depends on* a relation; it cannot say whether the routine reads or writes
    it. Where body analysis established ``write``, the catalog dependency for
    that same pair becomes corroborating evidence on the typed edge -- a second
    ``fact_source`` -- never a competing generic ``reference`` edge and never a
    downgrade.

    **Status is owned by analysis, not by resolution.** A routine analyzed
    completely stays ``complete`` even when what it names lies outside the
    indexed scope. Unresolved evidence qualifies a *negative query*; it does not
    retroactively make the analysis incomplete.

    **Catalog certainty does not override snapshot scope.** ``tgfoid`` may name
    the invoked function exactly, but if that function was not enumerated here
    there is no node to point at: the observation is recorded ``unresolved``
    with the authoritative identity preserved, and no edge is claimed.

    Args:
        conn: An open PostgreSQL connection.
        schema: One schema to confine the scan to, or ``None`` for all
            non-system schemas.

    Returns:
        ``{"objects": [...], "members": [...], "observations": [...]}`` in the
        database index's own vocabulary.

    Raises:
        DatabaseError: When a definition cannot be retrieved for an object the
            provider claims to support. That is an infrastructure failure and
            must stop the run -- publishing it as ``unsupported`` would launder
            a permissions or connection defect into a capability statement.
    """
    from rey_lib.db.postgres_references import (
        ANALYZABLE_LANGUAGES, analyse_routine, analyse_view,
    )

    objects: list[dict[str, Any]] = []
    members: list[dict[str, Any]] = []
    observations: list[dict[str, Any]] = []
    #: Where body analysis established a typed relationship, so a later catalog
    #: dependency for the same pair corroborates rather than competes.
    typed: dict[tuple[str, str, str, str], str] = {}

    routines = _reference_routines(conn, schema)
    relations = _reference_relations(conn, schema)
    triggers = _reference_triggers(conn, schema)
    builtins = _builtin_functions(conn)
    outputs_of = _call_outputs(routines)
    columns_of = _relation_columns(relations)
    analyses = [
        analyse_routine(routine["definition"], str(routine["language"]).lower(), outputs_of,
                        columns_of)
        if str(routine["language"]).lower() in ANALYZABLE_LANGUAGES
        else _unsupported()
        for routine in routines
    ]
    # A table a routine creates is in the index like any table (#1469): one
    # already in the model is that table, replaced; one that is not is a temp.
    relations.extend(_created_tables(relations, analyses, schema))
    # (schema, name) -> every object of that name. A list rather than a set
    # because identity includes object_type and signature: a body names
    # `control.f_x` and the snapshot must supply the rest, or say it cannot.
    in_scope: dict[tuple[str, str], list[dict[str, str]]] = {}
    for candidate in (*relations, *routines, *triggers):
        in_scope.setdefault(
            (candidate["schema"], candidate["name"]), []
        ).append({
            "schema": candidate["schema"], "name": candidate["name"],
            "object_type": candidate["object_type"],
            "signature": candidate.get("signature", ""),
        })
    # Column derivations (#1425): bound against this same snapshot.
    binder = _DerivationBinder(in_scope, relations, routines)
    view_inputs = _view_input_columns(conn, schema)

    for trigger in triggers:
        objects.append({
            "schema_name": trigger["schema"], "object_name": trigger["name"],
            "object_type": "trigger", "signature": "",
            "provider_object_id": str(trigger["oid"]),
            "definition_hash": trigger["definition_hash"],
            "definition": trigger.get("definition", ""),
            # Both of a trigger's relationships come from the catalog, so
            # analysis is complete by construction. It is enumerated as an
            # object because its edges originate from it -- an observation
            # whose source is not in the snapshot has nowhere to hang.
            "reference_analysis_status": "complete",
            # A trigger is invoked by the server, never bound and never called
            # with arguments, so it has no return shape to state.
            "returns_set": False, "return_type_kind": "",
        })

    for rel in relations:
        # A relation's outgoing kinds come from the catalog, so its reference
        # analysis is complete by construction. A view's definition is also read
        # for its column derivations (#1425), which can leave it partial.
        status = "complete"
        if rel["object_type"] in ("view", "materialized_view") and rel.get("definition"):
            status = _view_derivations(rel, analyse_view(rel["definition"], columns_of), binder,
                                       view_inputs, members, observations)
        objects.append({
            "schema_name": rel["schema"], "object_name": rel["name"],
            "object_type": rel["object_type"], "signature": "",
            "provider_object_id": str(rel["oid"]),
            "definition_hash": rel["definition_hash"],
            "reference_analysis_status": status,
            "definition": rel.get("definition", ""),
            # A relation does not return; the columns are stated as members.
            "returns_set": False, "return_type_kind": "",
        })
        for column in rel["columns"]:
            members.append({
                "schema_name": rel["schema"], "object_name": rel["name"],
                "object_type": rel["object_type"], "signature": "",
                "member_kind": "column", "member_name": column["name"],
                "ordinal": column["ordinal"], "data_type": column["data_type"],
                "member_mode": "", "provider_member_id": "",
                # A column is not an argument and is never omittable.
                "has_default": False,
            })

    for routine, analysis in zip(routines, analyses):
        derived_members, derived, binding_gaps = binder.bind(
            routine, analysis, "routine_definition", routine["parameters"])
        objects.append({
            "schema_name": routine["schema"], "object_name": routine["name"],
            "object_type": routine["object_type"], "signature": routine["signature"],
            "provider_object_id": str(routine["oid"]),
            "definition_hash": routine["definition_hash"],
            # A column derivation not established is a gap in what analysis
            # established (#1425), published beside the reference gaps.
            "reference_analysis_status": (
                "partial" if (binding_gaps or analysis.derivation_gaps)
                and analysis.status == "complete" else analysis.status
            ),
            "definition": routine["definition"],
            # The return SHAPE, which the signature cannot carry:
            # pg_get_function_identity_arguments is arguments only. Both are
            # needed and neither implies the other -- SETOF of a base type is
            # row-shaped because of the set, and a plain composite return is
            # row-shaped because of the type.
            "returns_set": routine["returns_set"],
            "return_type_kind": routine["return_type_kind"],
        })
        # A routine's arguments are its members, exactly as a relation's columns
        # are. Until now only relations emitted members, so nothing could say
        # what a routine takes.
        for parameter in routine["parameters"]:
            members.append({
                "schema_name": routine["schema"],
                "object_name": routine["name"],
                "object_type": routine["object_type"],
                # Carried because members are joined to their object on
                # (schema, name, type, signature).
                "signature": routine["signature"],
                "member_kind": "parameter",
                "provider_member_id": "",
                **parameter,
            })
        # The columns of its returned result (#1481): RETURN members, its result's
        # structure -- never parameters.
        for returned in routine.get("returns") or ():
            members.append({
                "schema_name": routine["schema"], "object_name": routine["name"],
                "object_type": routine["object_type"], "signature": routine["signature"],
                "member_kind": "return", "member_mode": "", "provider_member_id": "",
                "has_default": False, **returned,
            })
        origin = (routine["schema"], routine["name"], routine["object_type"],
                  routine["signature"])
        # Creating a table is not writing to an existing one: it is the output of
        # the workflow from what its query reads (#1469).
        created = {one.name for one in getattr(analysis, "created", ())}
        for kind, names in (("read", analysis.reads), ("write", analysis.writes),
                            ("call", analysis.calls), ("derivation_output", created)):
            for written in sorted(names):
                target = _target(written, in_scope, kind, builtins)
                if target is None:
                    continue
                typed[(origin[0], origin[1], target["schema"], target["name"])] = kind
                # One observation per operation, so the routine's reference keeps
                # every operation its body performs (#1469).
                for operation in _operations(analysis, written, kind):
                    observations.append(_observation(
                        origin, target, kind, routine["definition_hash"],
                        fact_source="parsed", evidence="routine_definition",
                        observed_target=written, operation=operation,
                    ))
        for gap in analysis.gaps:
            observations.append(_observation(
                origin, None, "call", routine["definition_hash"],
                fact_source="parsed", evidence="analysis_gap",
                observed_target=gap,
            ))
        for gap in analysis.derivation_gaps:
            observations.append(_observation(
                origin, None, "derivation_input", routine["definition_hash"],
                fact_source="parsed", evidence="analysis_gap",
                observed_target=gap,
            ))
        members.extend(derived_members)
        observations.extend(derived)
        members_of, observed = _statement_rows(routine, origin, analysis, in_scope, builtins)
        members.extend(members_of)
        observations.extend(observed)

    observations.extend(
        _catalog_observations(conn, schema, in_scope, typed, relations,
                              routines, triggers)
    )
    return {"objects": objects, "members": members, "observations": observations}


def _statement_rows(
    routine: dict[str, Any], origin: tuple[str, str, str, str], analysis: Any,
    in_scope: dict[tuple[str, str], list[dict[str, str]]],
    builtins: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """A routine's statements as members of it, and what each references (#1469).

    Each statement is a ``statement`` member: its path the member name, its order
    the ordinal, its operation type the member mode, its text the expression and
    its line the source line. What it reads, writes and calls is observed IN that
    statement, resolved as the routine's own references are; a gap -- dynamic SQL,
    an unreadable fragment -- is an unresolved ``analysis_gap`` from it. The
    routine's own references are untouched.
    """
    members: list[dict[str, Any]] = []
    observations: list[dict[str, Any]] = []
    for statement in getattr(analysis, "statements", ()):
        member = ("statement", statement.path, statement.ordinal)
        members.append({
            "schema_name": origin[0], "object_name": origin[1],
            "object_type": origin[2], "signature": origin[3],
            "member_kind": "statement", "member_name": statement.path,
            "ordinal": statement.ordinal, "data_type": "",
            "member_mode": statement.operation, "provider_member_id": "",
            "has_default": False, "expression": statement.expression,
            # What its text is written in, as the analysis read it (#1577).
            "language": statement.language,
            "source_line": statement.line,
        })
        for kind, names in (("read", statement.reads), ("write", statement.writes),
                            ("call", statement.calls),
                            ("derivation_output", statement.creates)):
            for written in sorted(names):
                for operation in _operations(statement, written, kind):
                    observations.append(_observation(
                        origin, _target(written, in_scope, kind, builtins), kind,
                        routine["definition_hash"], fact_source="parsed",
                        evidence="routine_definition", observed_target=written,
                        statement_ordinal=statement.ordinal, from_member=member,
                        source_line=statement.line, operation=operation,
                    ))
        for gap in statement.gaps:
            observations.append(_observation(
                origin, None, "call", routine["definition_hash"], fact_source="parsed",
                evidence="analysis_gap", observed_target=gap,
                statement_ordinal=statement.ordinal, from_member=member,
                source_line=statement.line,
            ))
        observations.extend(_value_rows(routine, origin, analysis, statement, member))
    members.extend(_variable_rows(origin, analysis))
    return members, observations


def _variable_rows(origin: tuple[str, str, str, str], analysis: Any) -> list[dict[str, Any]]:
    """A routine's declared variables as members of it (#1469)."""
    return [{
        "schema_name": origin[0], "object_name": origin[1],
        "object_type": origin[2], "signature": origin[3],
        "member_kind": "variable", "member_name": variable.name,
        "ordinal": variable.ordinal, "data_type": variable.data_type,
        "member_mode": "", "provider_member_id": "", "has_default": bool(variable.default),
        "expression": variable.default or None, "source_line": variable.line,
    } for variable in getattr(analysis, "declared", ())]


def _value_rows(
    routine: dict[str, Any], origin: tuple[str, str, str, str], analysis: Any,
    statement: Any, member: tuple[str, str, int],
) -> list[dict[str, Any]]:
    """What a statement assigns and uses, as derivations to and from the variable (#1469).

    An assignment is ``derivation_output`` from the statement to the variable or
    parameter, its ``statement_ordinal`` the assigning statement. A use is
    ``derivation_input`` observed in the statement, one per assignment that can
    reach it -- its ``statement_ordinal`` that assignment, 0 the initial value --
    so a value is traced only from where it can come from.
    """
    holders = {parameter["member_name"]: ("parameter", parameter["member_name"],
                                         parameter["ordinal"])
               for parameter in routine.get("parameters") or () if parameter["member_name"]}
    holders.update({variable.name: ("variable", variable.name, variable.ordinal)
                    for variable in getattr(analysis, "declared", ())})
    own = {"schema": origin[0], "name": origin[1], "object_type": origin[2],
           "signature": origin[3], "resolution": "exact"}
    rows: list[dict[str, Any]] = []
    flows = [("derivation_output", name, statement.ordinal) for name in sorted(statement.assigns)]
    flows += [("derivation_input", name, source)
              for name, sources in sorted(statement.uses.items()) for source in sorted(sources)]
    for kind, name, source in flows:
        holder = holders.get(name)
        if holder is None:
            continue
        rows.append({
            **_observation(origin, own, kind, routine["definition_hash"], fact_source="parsed",
                           evidence="routine_definition", observed_target=name,
                           statement_ordinal=source, from_member=member,
                           source_line=statement.line),
            "to_member_kind": holder[0], "to_member_name": holder[1], "to_ordinal": holder[2],
        })
    return rows


def _unsupported() -> Any:
    from rey_lib.db.postgres_references import RoutineAnalysis

    return RoutineAnalysis(status="unsupported")


def _relation_columns(relations: list[dict[str, Any]]) -> Any:
    """A relation, as a body names it, to its columns in order (#1481): what a
    ``*`` expands against. Bound as :func:`_target` binds a read: a qualified name
    naming exactly one relation of this scan; anything else is not known."""
    columns: dict[tuple[str, str], list[list[str]]] = {}
    for relation in relations:
        columns.setdefault((relation["schema"], relation["name"]), []).append(
            [column["name"] for column in sorted(relation["columns"],
                                                 key=lambda one: one["ordinal"])])

    def columns_of(written: str) -> list[str] | None:
        schema_name, _, name = written.rpartition(".")
        found = columns.get((schema_name, name), [])
        return found[0] if schema_name and len(found) == 1 else None

    return columns_of


def _call_outputs(routines: list[dict[str, Any]]) -> Any:
    """For a procedure as a CALL names it, the argument positions it gives back (#1469).

    Bound as :func:`_target` binds a call: a qualified name naming exactly one
    procedure of this scan. Anything else gives nothing back that is known.
    """
    procedures: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for routine in routines:
        if routine["object_type"] == "procedure":
            procedures.setdefault((routine["schema"], routine["name"]), []).append(routine)

    def outputs_of(written: str) -> dict[int, str]:
        schema_name, _, name = written.rpartition(".")
        found = procedures.get((schema_name, name), [])
        if not schema_name or len(found) != 1:
            return {}
        ordered = sorted(found[0]["parameters"], key=lambda one: one["ordinal"])
        return {position: str(parameter["member_mode"])
                for position, parameter in enumerate(ordered, start=1)
                if parameter["member_mode"] in ("OUT", "INOUT")}

    return outputs_of


def _builtin_functions(conn: Any) -> frozenset[str]:
    """The functions PostgreSQL itself supplies, by name, as this server states them (#1469).

    Read from the catalog at indexing time -- never a list kept here -- so a call
    to one is known for what it is: built in, not an application call that
    failed to resolve.
    """
    return frozenset(name for (name,) in _reference_rows(conn, """
        SELECT DISTINCT p.proname
        FROM pg_proc p
        WHERE p.pronamespace = 'pg_catalog'::regnamespace
    """, []))


#: What a table a routine creates is, when the database model does not hold it.
_TEMP = "temp"


def _created_tables(
    relations: list[dict[str, Any]], analyses: list[Any], schema: str | None,
) -> list[dict[str, Any]]:
    """The tables routines create that the database model does not hold (#1469).

    Each is one object, as any table is, whichever routines create it: the
    creating routine and every routine using it bind to it. Its columns are its
    CREATE statements', in the order first stated, without a data type the
    statement does not state. A table the model holds is that table, replaced:
    the catalog states it. Outside a one-schema scan's schema it is out of scope,
    as that schema's tables are.
    """
    modelled = {(rel["schema"], rel["name"]) for rel in relations}
    columns_of: dict[tuple[str, str], dict[str, None]] = {}
    for analysis in analyses:
        for table in getattr(analysis, "created", ()):
            table_schema, _, name = table.name.rpartition(".")
            if not table_schema or (table_schema, name) in modelled:
                continue
            if schema is not None and table_schema not in (schema, "pg_temp"):
                continue
            columns_of.setdefault((table_schema, name), {}).update(
                dict.fromkeys(table.columns))
    return [{
        "oid": "", "schema": table_schema, "name": name, "object_type": _TEMP,
        # Like a table, it has no definition of its own to hash.
        "definition_hash": "", "definition": "",
        "columns": [{"name": column, "ordinal": ordinal, "data_type": ""}
                    for ordinal, column in enumerate(columns, start=1)],
    } for (table_schema, name), columns in sorted(columns_of.items())]


def _view_derivations(
    view: dict[str, Any], analysis: Any, binder: "_DerivationBinder",
    view_inputs: dict[Any, set[tuple[str, str, str]]],
    members: list[dict[str, Any]], observations: list[dict[str, Any]],
) -> str:
    """One view's column derivations (#1425), its catalog inputs, and its status.

    The catalog supplies dependency evidence -- the input columns the view
    uses -- as member-level ``read`` observations; the parse supplies which
    input becomes which output and how. Each difference between the two is an
    ``analysis_gap``, never hidden (G7).
    """
    origin = (view["schema"], view["name"], view["object_type"], "")
    catalogued = {
        one for one in view_inputs.get(view["oid"], set())
        if (one[0], one[1]) != (view["schema"], view["name"])
    }
    for schema_name, relation, column in sorted(catalogued):
        target = _target(f"{schema_name}.{relation}", binder._in_scope, "read")  # noqa: SLF001
        ordinal = next((c["ordinal"] for c in binder._columns.get(  # noqa: SLF001
            (schema_name, relation), ()) if c["name"] == column), 0)
        resolved = target["resolution"] == "exact" and ordinal > 0
        observations.append({
            **_catalog_edge(origin, target if resolved else None, "read",
                            view["definition_hash"], "view_definition"),
            "to_member_kind": "column" if resolved else "",
            "to_member_name": column if resolved else "",
            "to_ordinal": ordinal if resolved else 0,
            "observed_target": f"{schema_name}.{relation}.{column}",
        })
    if analysis.status in ("unparsed", "unsupported"):
        return analysis.status
    derived_members, derived, binding_gaps = binder.bind(view, analysis, "view_definition")
    reasons = list(analysis.derivation_gaps) + binder.view_cross_check(
        view, analysis, derived, catalogued)
    for reason in reasons:
        observations.append(_observation(
            origin, None, "reference", view["definition_hash"],
            fact_source="parsed", evidence="analysis_gap", observed_target=reason,
        ))
    members.extend(derived_members)
    observations.extend(derived)
    return "partial" if binding_gaps or reasons else "complete"


def _view_input_columns(conn: Any, schema: str | None) -> dict[Any, set[tuple[str, str, str]]]:
    """Each view's input columns, as the catalog records them (``pg_depend.refobjsubid``).

    Dependency evidence only: which columns a view's query uses, not which
    output each becomes.
    """
    found: dict[Any, set[tuple[str, str, str]]] = {}
    for oid, nsp, relation, column in _reference_rows(conn, """
        SELECT DISTINCT v.oid, tn.nspname, t.relname, a.attname
        FROM pg_class v
        JOIN pg_namespace n ON n.oid = v.relnamespace
        JOIN pg_rewrite rw ON rw.ev_class = v.oid
        JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = rw.oid
                        AND d.refclassid = 'pg_class'::regclass AND d.refobjsubid > 0
        JOIN pg_class t ON t.oid = d.refobjid
        JOIN pg_namespace tn ON tn.oid = t.relnamespace
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
        WHERE v.relkind IN ('v','m') AND v.oid <> t.oid
          AND n.nspname NOT IN ('pg_catalog','information_schema')
          AND (%s::text IS NULL OR n.nspname = %s::text)
    """, [schema, schema]):
        found.setdefault(oid, set()).add((nsp, relation, column))
    return found


_UNRESOLVED = {"schema": "", "name": "", "object_type": "", "signature": "",
               "resolution": "unresolved"}


def _target(
    written: str, in_scope: dict[tuple[str, str], list[dict[str, str]]], kind: str,
    builtins: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """One name as written, resolved against this scan's own object set.

    **An unqualified name never resolves.** "Unique in what we happened to
    index" is not proof that PostgreSQL bound the reference there -- resolution
    is ``search_path`` dependent, and this scan has no authoritative binding
    information. It is recorded unresolved with the name preserved.

    A qualified name resolves only when it names exactly one object. Two
    objects of that name -- overloaded routines -- is ``ambiguous``, not a
    coin toss: binding to the wrong one would be worse than admitting the
    uncertainty, and an ambiguous observation still records what was seen.

    Resolution also supplies the ``object_type`` and ``signature`` the body
    never stated. Identity includes both, so an observation carrying only a
    name cannot be joined to anything.

    The one unqualified binding that IS authoritative: the server searches a
    session's temporary tables before every schema on ``search_path``, so a
    relation named as a temp table a routine creates is that table (#1469).
    Functions are never looked up there.

    A call to a function PostgreSQL supplies (``builtins``, read from
    ``pg_catalog``) is ``builtin`` (#1469): not an application call that failed
    to resolve. ``pg_catalog`` is searched before every schema on ``search_path``,
    so an unqualified name it holds is its function. It has no node in the index.
    """
    if kind == "call" and written.rpartition(".")[0] in ("", "pg_catalog") \
            and written.rpartition(".")[2] in builtins:
        return {**dict(_UNRESOLVED), "resolution": "builtin"}
    if "." not in written:
        temporary = in_scope.get(("pg_temp", written), ())
        if kind != "call" and len(temporary) == 1:
            return {**temporary[0], "resolution": "exact"}
        return dict(_UNRESOLVED)
    schema, _, name = written.rpartition(".")
    candidates = in_scope.get((schema, name), ())
    if len(candidates) == 1:
        return {**candidates[0], "resolution": "exact"}
    if len(candidates) > 1:
        return {**dict(_UNRESOLVED), "resolution": "ambiguous"}
    return dict(_UNRESOLVED)


def _observation(
    origin: tuple[str, str, str, str],
    target: dict[str, Any] | None,
    kind: str,
    definition_hash: str,
    *,
    fact_source: str,
    evidence: str,
    observed_target: str,
    statement_ordinal: int = 0,
    from_member: tuple[str, str, int] | None = None,
    source_line: int | None = None,
    operation: str = "",
) -> dict[str, Any]:
    """One staged observation, in the index's own vocabulary.

    ``from_member`` is the member of ``origin`` it was observed in -- a statement
    (#1469) -- as (member_kind, member_name, ordinal); ``source_line`` its line;
    ``operation`` what it does to its target (``select``, ``insert`` ...), empty
    where it is not an operation.
    """
    resolved = bool(target and target["resolution"] == "exact")
    member_kind, member_name, member_ordinal = from_member or ("", "", 0)
    return {
        "from_schema_name": origin[0], "from_object_name": origin[1],
        "from_object_type": origin[2], "from_signature": origin[3],
        "from_member_kind": member_kind, "from_member_name": member_name,
        "from_ordinal": member_ordinal,
        "to_schema_name": target["schema"] if resolved else "",
        "to_object_name": target["name"] if resolved else "",
        "to_object_type": target["object_type"] if resolved else "",
        "to_signature": target["signature"] if resolved else "",
        "to_member_kind": "", "to_member_name": "", "to_ordinal": 0,
        "reference_kind": kind,
        "observed_target": observed_target,
        "resolution": (
            target["resolution"] if target else "unresolved"
        ) if not resolved else "exact",
        "observed_definition_hash": definition_hash,
        "statement_ordinal": statement_ordinal,
        "source_line": source_line or 0, "source_column": 0,
        "fact_source": fact_source, "evidence": evidence,
        "operation": operation,
    }


def _operations(analysed: Any, written: str, kind: str) -> list[str]:
    """Every operation a routine or statement performs on one relation of this
    kind (#1469) -- creating a table is the derivation_output to it (#1477); one
    empty operation where the kind is not an operation (a call)."""
    from rey_lib.db.postgres_references import (
        CREATE_OPERATIONS, READ_OPERATIONS, WRITE_OPERATIONS,
    )

    of_kind = {"read": READ_OPERATIONS, "write": WRITE_OPERATIONS,
               "derivation_output": CREATE_OPERATIONS}.get(kind, ())
    return sorted(operation for name, operation in getattr(analysed, "operations", ())
                  if name == written and operation in of_kind) or [""]


# -- column derivations (#1425) ------------------------------------------------

#: A member as the index names it: (member_kind, member_name, ordinal).
_Member = tuple[str, str, int]


def _identity(target: dict[str, Any]) -> tuple[str, str, str, str]:
    """An object's natural key, from a resolved target."""
    return (target["schema"], target["name"], target["object_type"],
            target.get("signature", ""))

#: Parameter modes whose values a routine gives back: its output columns.
_OUTPUT_CAPABLE = ("OUT", "INOUT", "TABLE")


class _DerivationBinder:
    """Binds an object's derivations to indexed members, and says what it could not.

    Columns In -> Transform -> Columns Out (#1425). Each transform becomes a
    ``transform`` member of the object that contains it; each input, output,
    condition and user-defined call becomes an observation **from that
    transform**. Inputs are staged that way -- observed in the object, naming
    what it read -- and publication stores them in data-flow direction.

    Binding follows :func:`_target`'s rules and adds the column: a relation
    must resolve exactly and hold the column; an unqualified column is settled
    at the innermost query level holding it -- one candidate is ``exact``,
    several ``ambiguous``. Everything that does not bind is an ``analysis_gap``
    observation, and the object is ``partial``.
    """

    def __init__(self, in_scope: dict[tuple[str, str], list[dict[str, str]]],
                 relations: list[dict[str, Any]],
                 routines: list[dict[str, Any]] | None = None) -> None:
        self._in_scope = in_scope
        self._columns = {
            (rel["schema"], rel["name"]): rel["columns"] for rel in relations
        }
        # A function read in FROM yields its output parameters as columns.
        self._parameters_of = {
            (one["schema"], one["name"], one["object_type"], one["signature"]):
                one["parameters"] for one in routines or ()
        }

    def bind(self, owner: dict[str, Any], analysis: Any, evidence: str,
             parameters: list[dict[str, Any]] | None = None,
             ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
        """Members, observations and the number of gaps for one object's derivations."""
        from rey_lib.db.postgres_references import SQL_FRAGMENT

        origin = (owner["schema"], owner["name"], owner["object_type"],
                  owner.get("signature", ""))
        self._origin, self._hash, self._evidence = origin, owner["definition_hash"], evidence
        self._parameters = list(parameters or ())
        self._variables = getattr(analysis, "variables", frozenset())
        # A declared variable's member, and what reaches each statement's uses (#1469).
        self._declared = {one.name: one.ordinal for one in getattr(analysis, "declared", ())}
        self._uses_at = {one.ordinal: one.uses for one in getattr(analysis, "statements", ())}
        self._own = {one.key: one for one in analysis.derivations}
        members: list[dict[str, Any]] = []
        observations: list[dict[str, Any]] = []
        gaps = 0
        for derivation in analysis.derivations:
            transform = ("transform", derivation.key, derivation.ordinal)
            output, data_type = self._output(owner, derivation)
            members.append({
                "schema_name": origin[0], "object_name": origin[1],
                "object_type": origin[2], "signature": origin[3],
                "member_kind": "transform", "member_name": derivation.key,
                "ordinal": derivation.ordinal, "data_type": data_type,
                "member_mode": derivation.role, "provider_member_id": derivation.key,
                "has_default": False, "expression": derivation.expression,
                # A transform's expression is SQL, as libpg_query read it (#1577).
                "language": SQL_FRAGMENT,
            })
            for one in derivation.inputs:
                for row in self._input(transform, derivation, one):
                    gaps += row["evidence"] == "analysis_gap"
                    observations.append(row)
            if output is not None:
                gaps += output["evidence"] == "analysis_gap"
                observations.append(output)
            for condition in derivation.conditions:
                observations.append(self._observe(
                    transform, origin, ("transform", condition, self._own[condition].ordinal),
                    "reference", "exact", condition, derivation))
            for called in sorted(derivation.calls):
                target = _target(called, self._in_scope, "call")
                if target["resolution"] == "exact":
                    # User-defined functions only; built-ins stay in the expression.
                    observations.append(self._observe(
                        transform, (target["schema"], target["name"],
                                    target["object_type"], target["signature"]),
                        None, "call", "exact", called, derivation))
        return members, observations, gaps

    # -- one input --------------------------------------------------------------

    def _input(self, transform: _Member, derivation: Any, one: Any,
               ) -> list[dict[str, Any]]:
        if one.position:
            inputs = [p for p in self._parameters if p["member_mode"] in _INPUT_CAPABLE]
            if one.position <= len(inputs):
                found = inputs[one.position - 1]
                return [self._observe(transform, self._origin,
                                      ("parameter", found["member_name"], found["ordinal"]),
                                      "derivation_input", "exact", one.observed, derivation)]
            return [self._gap(transform, "derivation_input", "unresolved",
                              f"{one.observed}: no such parameter", derivation)]
        levels: dict[int, list[tuple[str, Any]]] = {}
        unknowable: list[str] = []
        for kind, ref, level in one.candidates:
            if kind == "transforms":
                levels.setdefault(level, []).append(("transforms", ref))
            elif kind == "unknown":
                unknowable.append(ref)
            elif kind == "row":
                # A whole row read as a value: every column of the relation.
                target = _target(ref, self._in_scope, "read")
                if target["resolution"] != "exact":
                    unknowable.append(ref)
                    continue
                return [self._observe(transform, _identity(target),
                                      ("column", column["name"], column["ordinal"]),
                                      "derivation_input", "exact", one.observed, derivation)
                        for column in self._columns.get((target["schema"], target["name"]), ())]
            elif kind == "function":
                called, _, renamed = ref.partition("#")
                found = self._function_column(called, renamed, one.name)
                if found is None:
                    unknowable.append(called)
                elif found:
                    levels.setdefault(level, []).append(("column", found))
            else:
                target = _target(ref, self._in_scope, "read")
                if target["resolution"] != "exact":
                    unknowable.append(ref)
                    continue
                for column in self._columns.get((target["schema"], target["name"]), ()):
                    if column["name"] == one.name:
                        levels.setdefault(level, []).append(
                            ("column", (target, ("column", column["name"],
                                                 column["ordinal"]))))
        for level in sorted(levels):
            matches = levels[level]
            if len(matches) > 1 and one.merged:
                # A JOIN ... USING column: one value, read from every side.
                return [row for kind, match in matches
                        for row in self._matched(transform, kind, match, one, derivation)]
            if len(matches) > 1:
                return [self._gap(transform, "derivation_input", "ambiguous",
                                  f"{one.observed}: ambiguous column", derivation)]
            kind, match = matches[0]
            return self._matched(transform, kind, match, one, derivation)
        for parameter in self._parameters:
            if parameter["member_name"] == one.name:
                return [self._observe(transform, self._origin,
                                      ("parameter", parameter["member_name"],
                                       parameter["ordinal"]),
                                      "derivation_input", "exact", one.observed, derivation)]
        reaching = self._uses_at.get(derivation.routine_statement, {}).get(one.name)
        if one.name in self._declared and reaching:
            # A declared variable: from each assignment that reaches this
            # statement, never from every assignment to it (#1469). A name that
            # were also a column of an unindexed relation would be an error in
            # PL/pgSQL, so in a routine that runs, the declared name is the variable.
            member = ("variable", one.name, self._declared[one.name])
            return [self._observe(transform, self._origin, member, "derivation_input",
                                  "exact", one.observed, derivation, ordinal=source)
                    for source in sorted(reaching)]
        if unknowable:
            reason = f"{one.observed}: from {', '.join(sorted(set(unknowable)))}, not indexed"
        elif one.name in self._variables:
            reason = f"{one.observed}: a variable, no assignment reaching it is stated"
        else:
            reason = f"{one.observed}: binds to no column"
        return [self._gap(transform, "derivation_input", "unresolved", reason, derivation)]

    def _matched(self, transform: _Member, kind: str, match: Any, one: Any,
                 derivation: Any) -> list[dict[str, Any]]:
        """The exact input observations for one bound candidate."""
        if kind == "transforms":
            return [self._observe(transform, self._origin,
                                  ("transform", key, self._own[key].ordinal),
                                  "derivation_input", "exact", one.observed, derivation)
                    for key in match.split("|") if key in self._own]
        target, member = match
        return [self._observe(transform, _identity(target), member,
                              "derivation_input", "exact", one.observed, derivation)]

    def _function_column(self, called: str, renamed: str, name: str,
                         ) -> tuple[dict[str, Any], _Member] | None | tuple[()]:
        """The output parameter a function in FROM yields as column ``name``.

        ``None`` where the function is not one indexed object (a built-in, an
        overload, out of scope); ``()`` where it is, but yields no such column.
        """
        target = _target(called, self._in_scope, "call")
        if target["resolution"] != "exact":
            return None
        outputs = [p for p in self._parameters_of.get(_identity(target), ())
                   if p["member_mode"] in _OUTPUT_CAPABLE]
        aliases = [one for one in renamed.split(",") if one]
        if aliases:
            position = aliases.index(name) + 1 if name in aliases else 0
            found = outputs[position - 1] if 0 < position <= len(outputs) else None
        else:
            found = next((p for p in outputs if p["member_name"] == name), None)
        if found is None:
            return ()
        return target, ("parameter", found["member_name"], found["ordinal"])

    # -- one output -------------------------------------------------------------

    def _output(self, owner: dict[str, Any], derivation: Any,
                ) -> tuple[dict[str, Any] | None, str]:
        """The output observation, and the result's data type where it is stated."""
        transform = ("transform", derivation.key, derivation.ordinal)
        kind = derivation.output_kind
        if kind == "self":
            columns = owner.get("columns") or []
            if derivation.output_position <= len(columns):
                column = columns[derivation.output_position - 1]
                return (self._observe(transform, self._origin,
                                      ("column", column["name"], column["ordinal"]),
                                      "derivation_output", "exact",
                                      column["name"], derivation), column["data_type"])
            return (self._gap(transform, "derivation_output", "unresolved",
                              f"output {derivation.output_position}: no such column",
                              derivation), "unknown")
        if kind == "return":
            outputs = [p for p in self._parameters if p["member_mode"] in _OUTPUT_CAPABLE]
            returned = owner.get("returns") or []
            if not outputs and derivation.output_position <= len(returned):
                # The returned row's column at this position (#1481): a RETURN member.
                found = returned[derivation.output_position - 1]
                return (self._observe(transform, self._origin,
                                      ("return", found["member_name"], found["ordinal"]),
                                      "derivation_output", "exact",
                                      found["member_name"], derivation), found["data_type"])
            if derivation.output_position <= len(outputs):
                found = outputs[derivation.output_position - 1]
                return (self._observe(transform, self._origin,
                                      ("parameter", found["member_name"], found["ordinal"]),
                                      "derivation_output", "exact",
                                      found["member_name"], derivation), found["data_type"])
            return (self._gap(transform, "derivation_output", "unresolved",
                              f"returned column {derivation.output_position}: "
                              "the routine's return columns are not catalogued",
                              derivation), "unknown")
        if kind == "relation":
            target = _target(derivation.output_relation, self._in_scope, "write")
            columns = (self._columns.get((target["schema"], target["name"]), [])
                       if target["resolution"] == "exact" else [])
            column = next((c for c in columns if c["name"] == derivation.output_column), None)
            if column is None and not derivation.output_column \
                    and derivation.output_position <= len(columns):
                column = columns[derivation.output_position - 1]
            if column is not None:
                return (self._observe(transform, (target["schema"], target["name"],
                                                  target["object_type"], target["signature"]),
                                      ("column", column["name"], column["ordinal"]),
                                      "derivation_output", "exact",
                                      f"{derivation.output_relation}.{column['name']}",
                                      derivation), column["data_type"])
            return (self._gap(transform, "derivation_output", "unresolved",
                              f"{derivation.output_relation}."
                              f"{derivation.output_column or derivation.output_position}: "
                              "not indexed", derivation), "unknown")
        if kind == "variable":
            # A SELECT INTO: assigned at its statement (#1469).
            name = derivation.output_column
            parameter = next((p for p in self._parameters if p["member_name"] == name), None)
            member = (("parameter", name, parameter["ordinal"]) if parameter
                      else ("variable", name, self._declared[name])
                      if name in self._declared else None)
            if member is None:
                return (self._gap(transform, "derivation_output", "unresolved",
                                  f"into {name or derivation.output_position}: "
                                  "not a traced variable", derivation), "unknown")
            return (self._observe(transform, self._origin, member, "derivation_output",
                                  "exact", name, derivation,
                                  ordinal=derivation.routine_statement), "")
        return None, "unknown"

    # -- rows -------------------------------------------------------------------

    def _observe(self, transform: _Member, target: tuple[str, str, str, str],
                 member: _Member | None, kind: str, resolution: str, observed: str,
                 derivation: Any, ordinal: int | None = None) -> dict[str, Any]:
        """One observation from a transform of this object. ``ordinal``: on a
        variable's derivation, the assignment its value comes from (#1469)."""
        exact = resolution == "exact"
        return {
            "from_schema_name": self._origin[0], "from_object_name": self._origin[1],
            "from_object_type": self._origin[2], "from_signature": self._origin[3],
            "from_member_kind": transform[0], "from_member_name": transform[1],
            "from_ordinal": transform[2],
            "to_schema_name": target[0] if exact else "",
            "to_object_name": target[1] if exact else "",
            "to_object_type": target[2] if exact else "",
            "to_signature": target[3] if exact else "",
            "to_member_kind": member[0] if exact and member else "",
            "to_member_name": member[1] if exact and member else "",
            "to_ordinal": member[2] if exact and member else 0,
            "reference_kind": kind, "observed_target": observed,
            "resolution": resolution,
            "observed_definition_hash": self._hash,
            "statement_ordinal": derivation.statement_ordinal if ordinal is None else ordinal,
            "source_line": 0, "source_column": 0,
            "fact_source": "parsed",
            "evidence": self._evidence if exact else "analysis_gap",
        }

    def _gap(self, transform: _Member, kind: str, resolution: str, reason: str,
             derivation: Any) -> dict[str, Any]:
        return self._observe(transform, self._origin, None, kind, resolution, reason,
                             derivation)

    def view_cross_check(self, view: dict[str, Any], analysis: Any,
                         observations: list[dict[str, Any]],
                         catalogued: set[tuple[str, str, str]]) -> list[str]:
        """G7: the input columns parsed for a view against those the catalog states.

        Parsed inputs are every column a transform reads plus those read only to
        order the result; the catalog's are ``pg_depend``'s column dependencies.
        Each difference is a reason, which the caller publishes as a gap.
        """
        parsed = {
            (row["to_schema_name"], row["to_object_name"], row["to_member_name"])
            for row in observations
            if row["reference_kind"] == "derivation_input"
            and row["resolution"] == "exact" and row["to_member_kind"] == "column"
            and (row["to_schema_name"], row["to_object_name"])
            != (view["schema"], view["name"])
        }
        for one in getattr(analysis, "ordering", ()):
            for kind, ref, _level in one.candidates:
                target = _target(ref, self._in_scope, "read") if kind == "relation" else None
                if target and target["resolution"] == "exact":
                    parsed.add((target["schema"], target["name"], one.name))
        missing = sorted(catalogued - parsed)
        extra = sorted(parsed - catalogued)
        return ([f"catalog input column {'.'.join(one)} is read by no parsed transform"
                 for one in missing]
                + [f"parsed input column {'.'.join(one)} is not a catalog dependency"
                   for one in extra])

#: Relation kinds the index admits as objects. Indexes and constraints are
#: deliberately absent: a foreign key is already an edge between members, an
#: index answers none of the questions the graph exists for, and admitting them
#: would add nodes nothing traverses.
_RELKIND_TO_OBJECT_TYPE = {
    "r": "table", "p": "table", "v": "view", "m": "materialized_view",
    "S": "sequence",
}
_PROKIND_TO_OBJECT_TYPE = {"f": "function", "p": "procedure", "a": "function",
                           "w": "function"}


def _reference_relations(conn: Any, schema: str | None) -> list[dict[str, Any]]:
    """Relations in scope, with their columns and a definition hash.

    A table has no definition, so its hash is empty -- the freshness anchor for
    a relation is its catalog identity, and inventing a hash would imply an
    analysis that never happened.
    """
    rows = _reference_rows(conn, """
        SELECT c.oid, n.nspname, c.relname, c.relkind,
               CASE WHEN c.relkind IN ('v','m')
                    THEN pg_get_viewdef(c.oid, true) ELSE '' END AS definition
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = ANY(%s)
          AND n.nspname NOT IN ('pg_catalog','information_schema')
          AND n.nspname NOT LIKE 'pg_%%'
          AND (%s::text IS NULL OR n.nspname = %s::text)
        ORDER BY n.nspname, c.relname
    """, [list(_RELKIND_TO_OBJECT_TYPE), schema, schema])

    relations = []
    for oid, nsp, name, relkind, definition in rows:
        columns = _reference_rows(conn, """
            SELECT a.attname, a.attnum, format_type(a.atttypid, a.atttypmod)
            FROM pg_attribute a
            WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY a.attnum
        """, [oid])
        relations.append({
            "oid": oid, "schema": nsp, "name": name,
            "object_type": _RELKIND_TO_OBJECT_TYPE[relkind],
            "definition_hash": sha256_text(definition) if definition else "",
            # Kept as well as hashed. The hash answers whether this changed;
            # the text answers what it says, which is what a reader opening the
            # object needs. Blank for a table, which has no definition.
            "definition": definition,
            "columns": [
                {"name": c[0], "ordinal": int(c[1]), "data_type": str(c[2])}
                for c in columns
            ],
        })
    return relations


def _reference_routines(conn: Any, schema: str | None) -> list[dict[str, Any]]:
    """Routines in scope, with the whole definition their analysis needs.

    The definition is retrieved, not the body: PL/pgSQL is parsed against its
    declared return type, so a body lifted out and re-wrapped makes an ordinary
    ``RETURN expr`` unparseable.

    Raises:
        DatabaseError: when a definition cannot be retrieved. The provider
            supports these routines, so a failure here is infrastructure, not a
            capability limit, and it must stop the run rather than be published
            as ``unsupported``.
    """
    # proallargtypes, NOT proargtypes, is the complete ordered argument list.
    # proargtypes and pg_get_function_identity_arguments carry INPUT arguments
    # only, so OUT, INOUT and TABLE arguments are invisible through them -- and
    # those are exactly what says whether a routine yields rows. Postgres leaves
    # proallargtypes NULL when every argument is IN, hence the COALESCE.
    #
    # The return kind is normalized HERE, at the provider, so nothing downstream
    # ever sees a pg_type.typtype letter. A domain is resolved to what it is a
    # domain over.
    rows = _reference_rows(conn, """
        SELECT p.oid, n.nspname, p.proname, p.prokind, l.lanname,
               pg_get_function_identity_arguments(p.oid),
               ARRAY(SELECT format_type(a.t, NULL)
                     FROM unnest(COALESCE(p.proallargtypes,
                                          p.proargtypes::oid[]))
                          WITH ORDINALITY AS a(t, ord)
                     ORDER BY a.ord),
               p.proargnames,
               p.proargmodes::text[],
               p.pronargdefaults,
               p.proretset,
               CASE
                   WHEN rt.typname = 'void'   THEN 'void'
                   WHEN rt.typname = 'record' THEN 'record'
                   WHEN COALESCE(bt.typtype, rt.typtype) = 'c' THEN 'composite'
                   ELSE 'scalar'
               END
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        JOIN pg_language l ON l.oid = p.prolang
        JOIN pg_type rt ON rt.oid = p.prorettype
        LEFT JOIN pg_type bt
          ON rt.typtype = 'd' AND bt.oid = rt.typbasetype
        WHERE n.nspname NOT IN ('pg_catalog','information_schema')
          AND n.nspname NOT LIKE 'pg_%%'
          AND (%s::text IS NULL OR n.nspname = %s::text)
        ORDER BY n.nspname, p.proname
    """, [schema, schema])

    routines = []
    for (oid, nsp, name, prokind, language, signature, arg_types, arg_names,
         arg_modes, n_defaults, returns_set, return_type_kind) in rows:
        try:
            definition = _reference_rows(
                conn, "SELECT pg_get_functiondef(%s)", [oid])[0][0]
        except Exception as exc:
            raise DatabaseError(
                f"postgres_utils: the definition of {nsp}.{name} could not be "
                f"retrieved, so this scan cannot state what it references: "
                f"{_reason(exc)}"
            ) from None
        routines.append({
            "oid": oid, "schema": nsp, "name": name,
            "object_type": _PROKIND_TO_OBJECT_TYPE.get(prokind, "function"),
            "signature": str(signature or ""),
            "language": language, "definition": definition,
            "definition_hash": sha256_text(definition),
            "returns_set": bool(returns_set),
            "return_type_kind": str(return_type_kind or "scalar"),
            "parameters": _routine_parameters(
                arg_types, arg_names, arg_modes, n_defaults,
            ),
            "returns": [],
        })
    _attach_return_columns(conn, routines)
    return routines


def _attach_return_columns(conn: Any, routines: list[dict[str, Any]]) -> None:
    """Each routine's returned columns (#1481): the columns of the row type it
    returns -- a table's, a view's or a composite type's (a domain over one too) --
    in their order, where its parameters state no outputs of their own.

    The structure of its result, not its parameter interface: they become RETURN
    members, never OUT parameters. A routine returning a scalar, void or an
    anonymous record returns no columns the catalog states.
    """
    wanted = {routine["oid"]: routine for routine in routines
              if routine["return_type_kind"] == "composite"
              and not any(p["member_mode"] in _OUTPUT_CAPABLE for p in routine["parameters"])}
    if not wanted:
        return
    for oid, name, ordinal, data_type in _reference_rows(conn, """
        SELECT p.oid, a.attname, a.attnum, format_type(a.atttypid, a.atttypmod)
        FROM pg_proc p
        JOIN pg_type rt ON rt.oid = p.prorettype
        LEFT JOIN pg_type bt ON rt.typtype = 'd' AND bt.oid = rt.typbasetype
        JOIN pg_attribute a ON a.attrelid = COALESCE(bt.typrelid, rt.typrelid)
        WHERE p.oid = ANY(%s) AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY p.oid, a.attnum
    """, [list(wanted)]):
        returns = wanted[oid]["returns"]
        returns.append({"member_name": str(name), "ordinal": len(returns) + 1,
                        "data_type": str(data_type or "")})


#: pg_proc.proargmodes letters, as the index states them. A letter never leaves
#: this module.
_ARG_MODES = {
    "i": "IN", "o": "OUT", "b": "INOUT", "v": "VARIADIC", "t": "TABLE",
}

#: The modes a caller can pass a value for, and so the modes a binding is
#: expected to map. pronargdefaults counts within THIS subsequence.
_INPUT_CAPABLE = ("IN", "INOUT", "VARIADIC")


def _routine_parameters(
    arg_types: Any,
    arg_names: Any,
    arg_modes: Any,
    n_defaults: Any,
) -> list[dict[str, Any]]:
    """One routine's arguments, in catalog order, with optionality resolved.

    The three catalog arrays are parallel and are zipped by ordinal. Two things
    about them are easy to get wrong and are handled explicitly:

    ``proargmodes`` is NULL when every argument is ``IN`` -- absence is a
    statement, not missing data. ``proargnames`` is NULL when the arguments are
    unnamed, which no routine in this estate does today; a name is filled with
    the empty string rather than letting the zip shorten and silently drop
    arguments off the end.

    ``pronargdefaults`` counts the trailing defaulted arguments **among the
    input-capable ones**, not among all of them. A routine with OUT or TABLE
    arguments mixed in has a complete list longer than its input list, so
    applying the count to the last N of the complete list marks the wrong
    arguments optional -- for ``f_file_profile_get`` it would mark the TABLE
    column ``profile`` defaulted and leave a genuinely optional input looking
    required.
    """
    types = list(arg_types or [])
    names = list(arg_names or [])
    modes = [_ARG_MODES.get(str(m), "IN") for m in list(arg_modes or [])]
    if not modes:
        modes = ["IN"] * len(types)

    parameters: list[dict[str, Any]] = []
    for ordinal, data_type in enumerate(types, start=1):
        parameters.append({
            "member_name": str(names[ordinal - 1]) if ordinal <= len(names) else "",
            "ordinal": ordinal,
            "data_type": str(data_type or ""),
            "member_mode": modes[ordinal - 1] if ordinal <= len(modes) else "IN",
            "has_default": False,
        })

    # The trailing N input-capable arguments, in their own order.
    inputs = [p for p in parameters if p["member_mode"] in _INPUT_CAPABLE]
    defaulted = int(n_defaults or 0)
    if defaulted > 0:
        for parameter in inputs[len(inputs) - defaulted:]:
            parameter["has_default"] = True
    return parameters


def _reference_triggers(conn: Any, schema: str | None) -> list[dict[str, Any]]:
    """Triggers in scope.

    Enumerated separately because a trigger is not a ``pg_class`` row, and
    omitted for a long time without anyone noticing: this estate has none, so
    the gap was latent. It matters because a trigger's two relationships
    ORIGINATE from it, and an observation whose source object is absent from
    the snapshot has nothing to attach to.
    """
    rows = _reference_rows(conn, """
        SELECT t.oid, n.nspname, t.tgname, pg_get_triggerdef(t.oid)
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE NOT t.tgisinternal
          AND n.nspname NOT IN ('pg_catalog','information_schema')
          AND (%s::text IS NULL OR n.nspname = %s::text)
        ORDER BY n.nspname, t.tgname
    """, [schema, schema])
    return [
        {
            "oid": oid, "schema": nsp, "name": name, "object_type": "trigger",
            "definition_hash": sha256_text(str(definition or "")),
        }
        for oid, nsp, name, definition in rows
    ]


def _catalog_observations(
    conn: Any,
    schema: str | None,
    in_scope: set,
    typed: dict,
    relations: list[dict[str, Any]],
    routines: list[dict[str, Any]],
    triggers: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """What the catalog knows, without overstating it.

    A view dependency and a foreign key are authoritative. A routine's
    ``pg_depend`` row on a relation is **not** typed: it says the definition
    depends on the relation and nothing about access direction, so it publishes
    as ``reference`` -- unless body analysis already established a typed
    relationship for that pair, in which case it corroborates that edge instead
    of competing with a weaker one.
    """
    out: list[dict[str, Any]] = []
    # OIDs are catalog-local: pg_class and pg_proc can use the same number.
    relations_by_oid = {r["oid"]: r for r in relations}
    routines_by_oid = {r["oid"]: r for r in routines}

    def origin_of(row: dict[str, Any]) -> tuple[str, str, str, str]:
        return (row["schema"], row["name"], row["object_type"],
                row.get("signature", ""))

    # Views: pg_rewrite/pg_depend is authoritative for what a view references.
    for oid, dep_oid in _reference_rows(conn, """
        SELECT DISTINCT v.oid, t.oid
        FROM pg_class v
        JOIN pg_namespace n ON n.oid = v.relnamespace
        JOIN pg_rewrite rw ON rw.ev_class = v.oid
        JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = rw.oid
        JOIN pg_class t ON d.refclassid = 'pg_class'::regclass AND t.oid = d.refobjid
        WHERE v.relkind IN ('v','m') AND t.relkind IN ('r','p','v','m')
          AND v.oid <> t.oid
          AND n.nspname NOT IN ('pg_catalog','information_schema')
          AND (%s::text IS NULL OR n.nspname = %s::text)
    """, [schema, schema]):
        view, target = relations_by_oid.get(oid), relations_by_oid.get(dep_oid)
        if view is None:
            continue
        out.append(_catalog_edge(origin_of(view), target, "reference",
                                 view["definition_hash"], "view_definition"))

    # A view may also depend on an exact function overload (#853). Read the
    # catalog dependency, rather than inferring a function from its SQL text.
    for oid, dep_oid in _reference_rows(conn, """
        SELECT DISTINCT v.oid, f.oid
        FROM pg_class v
        JOIN pg_namespace n ON n.oid = v.relnamespace
        JOIN pg_rewrite rw ON rw.ev_class = v.oid
        JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = rw.oid
        JOIN pg_proc f ON d.refclassid = 'pg_proc'::regclass AND f.oid = d.refobjid
        WHERE v.relkind IN ('v','m')
          AND n.nspname NOT IN ('pg_catalog','information_schema')
          AND (%s::text IS NULL OR n.nspname = %s::text)
    """, [schema, schema]):
        view, target = relations_by_oid.get(oid), routines_by_oid.get(dep_oid)
        if view is None:
            continue
        out.append(_catalog_edge(origin_of(view), target, "reference",
                                 view["definition_hash"], "view_definition"))

    # Triggers: BOTH relationships. tgrelid is the relation it is attached to;
    # tgfoid is the function it invokes -- the edge that makes
    # "table write -> trigger -> function" reachable at all.
    known_triggers = {(t["schema"], t["name"]) for t in (triggers or ())}
    for tgname, nsp, rel_oid, fn_oid in _reference_rows(conn, """
        SELECT t.tgname, n.nspname, t.tgrelid, t.tgfoid
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE NOT t.tgisinternal
          AND n.nspname NOT IN ('pg_catalog','information_schema')
          AND (%s::text IS NULL OR n.nspname = %s::text)
    """, [schema, schema]):
        if (nsp, tgname) not in known_triggers:
            # Its source object is not in this snapshot, so the observation has
            # nowhere to originate. Emitting it would be silently discarded by
            # publication's join, which is the failure mode this whole design
            # refuses.
            continue
        origin = (nsp, tgname, "trigger", "")
        out.append(_catalog_edge(origin, relations_by_oid.get(rel_oid), "trigger", "",
                                 "pg_trigger"))
        out.append(_catalog_edge(origin, routines_by_oid.get(fn_oid), "call", "",
                                 "pg_trigger"))

    # Foreign keys, member to member.
    for row in _reference_rows(conn, """
        SELECT sn.nspname, st.relname, sa.attname,  -- noqa: fk source
               tn.nspname, tt.relname, ta.attname
        FROM pg_constraint k
        JOIN pg_class st ON st.oid = k.conrelid
        JOIN pg_namespace sn ON sn.oid = st.relnamespace
        JOIN pg_class tt ON tt.oid = k.confrelid
        JOIN pg_namespace tn ON tn.oid = tt.relnamespace
        JOIN unnest(k.conkey) WITH ORDINALITY AS sk(attnum, ord) ON true
        JOIN unnest(k.confkey) WITH ORDINALITY AS tk(attnum, ord)
             ON tk.ord = sk.ord
        JOIN pg_attribute sa ON sa.attrelid = st.oid AND sa.attnum = sk.attnum
        JOIN pg_attribute ta ON ta.attrelid = tt.oid AND ta.attnum = tk.attnum
        WHERE k.contype = 'f'
          AND sn.nspname NOT IN ('pg_catalog','information_schema')
          AND (%s::text IS NULL OR sn.nspname = %s::text)
    """, [schema, schema]):
        s_nsp, s_rel, s_col, t_nsp, t_rel, t_col = row
        resolved = (t_nsp, t_rel) in in_scope
        out.append({
            "from_schema_name": s_nsp, "from_object_name": s_rel,
            "from_object_type": "table", "from_signature": "",
            "from_member_kind": "column", "from_member_name": s_col,
            "from_ordinal": 0,
            "to_schema_name": t_nsp if resolved else "",
            "to_object_name": t_rel if resolved else "",
            "to_object_type": "table" if resolved else "",
            "to_signature": "",
            "to_member_kind": "column" if resolved else "",
            "to_member_name": t_col if resolved else "", "to_ordinal": 0,
            "reference_kind": "foreign_key",
            "observed_target": f"{t_nsp}.{t_rel}.{t_col}",
            "resolution": "exact" if resolved else "unresolved",
            "observed_definition_hash": "", "statement_ordinal": 0,
            "source_line": 0, "source_column": 0,
            "fact_source": "catalog", "evidence": "foreign_key",
        })
    return out


def _catalog_edge(
    origin: tuple[str, str, str, str],
    target: dict[str, Any] | None,
    kind: str,
    definition_hash: str,
    evidence: str,
) -> dict[str, Any]:
    """One catalog fact, unresolved where its target is out of scope."""
    resolved = target is not None
    return {
        "from_schema_name": origin[0], "from_object_name": origin[1],
        "from_object_type": origin[2], "from_signature": origin[3],
        "from_member_kind": "", "from_member_name": "", "from_ordinal": 0,
        "to_schema_name": target["schema"] if resolved else "",
        "to_object_name": target["name"] if resolved else "",
        "to_object_type": target["object_type"] if resolved else "",
        "to_signature": target.get("signature", "") if resolved else "",
        "to_member_kind": "", "to_member_name": "", "to_ordinal": 0,
        "reference_kind": kind,
        "observed_target": (
            f"{target['schema']}.{target['name']}" if resolved
            else "(outside indexed scope)"
        ),
        "resolution": "exact" if resolved else "unresolved",
        "observed_definition_hash": definition_hash,
        "statement_ordinal": 0, "source_line": 0, "source_column": 0,
        "fact_source": "catalog", "evidence": evidence,
    }


def _reference_rows(conn: Any, sql: str, params: list[Any]) -> list[tuple]:
    """One catalog query, through the connection the caller already owns."""
    cursor = conn.cursor()
    try:
        cursor.execute(sql, params)
        return list(cursor.fetchall())
    finally:
        cursor.close()


#: How each kind the catalogue is consulted for is found (#3040): the class its row is of, the
#: statement that finds it from the identity the inventory states, and the rows of other classes
#: whose dependencies are its own -- a table's column defaults, a view's rewrite rule, a
#: domain's constraints. A kind that is not here is one the provider has no source for.
_DEPENDENCY_ROOTS: dict[str, tuple[str, str, str]] = {
    **{
        kind: (
            "pg_class",
            f"""
            SELECT c.oid FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %(schema)s AND c.relname = %(name)s AND c.relkind IN ({relkinds})
            """,
            extra,
        )
        for kind, relkinds, extra in (
            ("tables", "'r', 'p'", """
                UNION ALL
                SELECT 'pg_attrdef'::regclass, ad.oid FROM pg_attrdef ad
                JOIN root ON root.oid = ad.adrelid
            """),
            ("sequences", "'S'", ""),
            ("indexes", "'i', 'I'", ""),
            ("views", "'v'", """
                UNION ALL
                SELECT 'pg_rewrite'::regclass, rw.oid FROM pg_rewrite rw
                JOIN root ON root.oid = rw.ev_class
            """),
            ("materialized_views", "'m'", """
                UNION ALL
                SELECT 'pg_rewrite'::regclass, rw.oid FROM pg_rewrite rw
                JOIN root ON root.oid = rw.ev_class
            """),
        )
    },
    "types": (
        "pg_type",
        """
        SELECT t.oid FROM pg_type t
        JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE n.nspname = %(schema)s AND t.typname = %(name)s AND t.typtype IN ('e', 'd')
        """,
        """
        UNION ALL
        SELECT 'pg_constraint'::regclass, con.oid FROM pg_constraint con
        JOIN root ON root.oid = con.contypid
        """,
    ),
    "functions": ("pg_proc", "SELECT p.oid FROM pg_proc p WHERE p.oid = %(oid)s::oid", ""),
    "procedures": ("pg_proc", "SELECT p.oid FROM pg_proc p WHERE p.oid = %(oid)s::oid", ""),
    "triggers": (
        "pg_trigger", "SELECT tr.oid FROM pg_trigger tr WHERE tr.oid = %(oid)s::oid", "",
    ),
    "constraints": (
        "pg_constraint",
        """
        SELECT con.oid FROM pg_constraint con
        JOIN pg_class c ON c.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %(schema)s AND c.relname = %(table)s AND con.conname = %(name)s
        """,
        "",
    ),
    "schemas": (
        "pg_namespace", "SELECT n.oid FROM pg_namespace n WHERE n.nspname = %(name)s", "",
    ),
    # what hangs on a relation: found by the relation it hangs on, and its own name
    "rules": (
        "pg_rewrite",
        """
        SELECT r.oid FROM pg_rewrite r
        JOIN pg_class c ON c.oid = r.ev_class
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %(schema)s AND c.relname = %(table)s AND r.rulename = %(name)s
        """,
        "",
    ),
    "policies": (
        "pg_policy",
        """
        SELECT p.oid FROM pg_policy p
        JOIN pg_class c ON c.oid = p.polrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %(schema)s AND c.relname = %(table)s AND p.polname = %(name)s
        """,
        "",
    ),
    "extended_statistics": (
        "pg_statistic_ext",
        """
        SELECT s.oid FROM pg_statistic_ext s
        JOIN pg_namespace n ON n.oid = s.stxnamespace
        WHERE n.nspname = %(schema)s AND s.stxname = %(name)s
        """,
        "",
    ),
    # the objects of a schema that are no relation, by schema and name
    **{
        kind: (
            catalog,
            f"""
            SELECT x.oid FROM {catalog} x
            JOIN pg_namespace n ON n.oid = x.{namespace}
            WHERE n.nspname = %(schema)s AND x.{name} = %(name)s
            """,
            "",
        )
        for kind, catalog, namespace, name in (
            ("collations", "pg_collation", "collnamespace", "collname"),
            ("conversions", "pg_conversion", "connamespace", "conname"),
            ("text_search_configurations", "pg_ts_config", "cfgnamespace", "cfgname"),
            ("text_search_dictionaries", "pg_ts_dict", "dictnamespace", "dictname"),
            ("text_search_parsers", "pg_ts_parser", "prsnamespace", "prsname"),
            ("text_search_templates", "pg_ts_template", "tmplnamespace", "tmplname"),
        )
    },
    "aggregates": (
        "pg_proc",
        """
        SELECT p.oid FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = %(schema)s AND p.proname = %(name)s AND p.prokind = 'a'
            AND pg_get_function_identity_arguments(p.oid) = %(signature)s
        """,
        "",
    ),
    # the objects of the database, by name alone
    "extensions": (
        "pg_extension", "SELECT e.oid FROM pg_extension e WHERE e.extname = %(name)s", "",
    ),
    "languages": (
        "pg_language", "SELECT l.oid FROM pg_language l WHERE l.lanname = %(name)s", "",
    ),
    "access_methods": ("pg_am", "SELECT a.oid FROM pg_am a WHERE a.amname = %(name)s", ""),
    "event_triggers": (
        "pg_event_trigger", "SELECT t.oid FROM pg_event_trigger t WHERE t.evtname = %(name)s",
        "",
    ),
}

#: Every dependency the catalogue records for an object and for the rows that are its own,
#: each stated by the kind it is listed as. An array is its element and a row type its
#: relation; the system's own objects (those the server was built with) are not dependencies.
#: A dependency the inventory cannot state as an object it lists is returned as unresolved: the
#: answer is then incomplete, and its dependencies are not available.
#: A name inside a routine's text body (PL/pgSQL, or SQL written as a string) is not recorded
#: by the catalogue: the routine states the edges that are, and claims no other name absent.
#: Restoring such a script requires the restoring session to set check_function_bodies = off.
_DEPENDENCIES_STATEMENT = """
    WITH root AS ({root}),
    owner AS (
        SELECT '{root_class}'::regclass AS classid, root.oid AS objid FROM root
        {extra}
    ),
    recorded AS (
        SELECT d.refclassid AS cls, d.refobjid AS oid
        FROM owner o
        JOIN pg_depend d ON d.classid = o.classid AND d.objid = o.objid
        WHERE (d.refobjid >= 16384 OR d.refclassid = 'pg_namespace'::regclass)
            AND NOT (%(skip_owner)s AND d.deptype IN ('a', 'i')
                     AND d.refclassid = 'pg_class'::regclass)
    ),
    element AS (
        SELECT r.cls,
               CASE WHEN r.cls = 'pg_type'::regclass AND t.typcategory = 'A' AND t.typelem <> 0
                    THEN t.typelem ELSE r.oid END AS oid
        FROM recorded r
        LEFT JOIN pg_type t ON r.cls = 'pg_type'::regclass AND t.oid = r.oid
    ),
    relation AS (
        SELECT CASE WHEN e.cls = 'pg_type'::regclass AND t.typtype = 'c' AND t.typrelid <> 0
                    THEN 'pg_class'::regclass ELSE e.cls END AS cls,
               CASE WHEN e.cls = 'pg_type'::regclass AND t.typtype = 'c' AND t.typrelid <> 0
                    THEN t.typrelid ELSE e.oid END AS oid
        FROM element e
        LEFT JOIN pg_type t ON e.cls = 'pg_type'::regclass AND t.oid = e.oid
    ),
    others AS (
        SELECT DISTINCT r.cls, r.oid
        FROM relation r
        LEFT JOIN owner x ON x.classid = r.cls AND x.objid = r.oid
        WHERE x.objid IS NULL AND (r.oid >= 16384 OR r.cls = 'pg_namespace'::regclass)
    ),
    routines AS (
        SELECT p.pronamespace, p.proname, count(*) AS overloads
        FROM pg_proc p GROUP BY p.pronamespace, p.proname
    ),
    classified AS (
        SELECT k.cls, k.oid,
            CASE
                WHEN k.cls = 'pg_namespace'::regclass THEN 'schemas'
                WHEN k.cls = 'pg_class'::regclass THEN
                    CASE WHEN c.relkind IN ('r', 'p') THEN 'tables'
                         WHEN c.relkind = 'v' THEN 'views'
                         WHEN c.relkind = 'm' THEN 'materialized_views'
                         WHEN c.relkind = 'S' THEN 'sequences' END
                WHEN k.cls = 'pg_type'::regclass THEN
                    CASE WHEN t.typtype IN ('e', 'd') THEN 'types' END
                WHEN k.cls = 'pg_proc'::regclass AND r.overloads = 1 THEN
                    CASE p.prokind WHEN 'f' THEN 'functions' WHEN 'p' THEN 'procedures'
                                   WHEN 'a' THEN 'aggregates' END
                WHEN k.cls = 'pg_collation'::regclass THEN 'collations'
                WHEN k.cls = 'pg_ts_config'::regclass THEN 'text_search_configurations'
                WHEN k.cls = 'pg_ts_dict'::regclass THEN 'text_search_dictionaries'
                WHEN k.cls = 'pg_ts_parser'::regclass THEN 'text_search_parsers'
                WHEN k.cls = 'pg_ts_template'::regclass THEN 'text_search_templates'
            END AS kind,
            COALESCE(c.relnamespace, t.typnamespace, p.pronamespace, co.collnamespace,
                     tc.cfgnamespace, td.dictnamespace, tp.prsnamespace, tt.tmplnamespace,
                     CASE WHEN k.cls = 'pg_namespace'::regclass THEN k.oid END) AS ns_oid,
            COALESCE(c.relname, t.typname, p.proname, co.collname, tc.cfgname, td.dictname,
                     tp.prsname, tt.tmplname, sn.nspname) AS object_name,
            backing.oid IS NOT NULL AS backs_a_constraint
        FROM others k
        LEFT JOIN pg_class c ON k.cls = 'pg_class'::regclass AND c.oid = k.oid
        LEFT JOIN pg_type t ON k.cls = 'pg_type'::regclass AND t.oid = k.oid
        LEFT JOIN pg_proc p ON k.cls = 'pg_proc'::regclass AND p.oid = k.oid
        LEFT JOIN routines r ON r.pronamespace = p.pronamespace AND r.proname = p.proname
        LEFT JOIN pg_collation co ON k.cls = 'pg_collation'::regclass AND co.oid = k.oid
        LEFT JOIN pg_ts_config tc ON k.cls = 'pg_ts_config'::regclass AND tc.oid = k.oid
        LEFT JOIN pg_ts_dict td ON k.cls = 'pg_ts_dict'::regclass AND td.oid = k.oid
        LEFT JOIN pg_ts_parser tp ON k.cls = 'pg_ts_parser'::regclass AND tp.oid = k.oid
        LEFT JOIN pg_ts_template tt ON k.cls = 'pg_ts_template'::regclass AND tt.oid = k.oid
        LEFT JOIN pg_namespace sn ON k.cls = 'pg_namespace'::regclass AND sn.oid = k.oid
        LEFT JOIN pg_constraint backing ON c.relkind IN ('i', 'I') AND backing.conindid = k.oid
    )
    SELECT 'owner'::text AS status, NULL::text AS kind, NULL::text AS schema_name,
           NULL::text AS object_name
    FROM root
    UNION ALL
    SELECT DISTINCT CASE WHEN z.kind IS NULL THEN 'unresolved' ELSE 'resolved' END,
           z.kind, ns.nspname::text, z.object_name::text
    FROM classified z
    LEFT JOIN pg_namespace ns ON ns.oid = z.ns_oid
    WHERE NOT z.backs_a_constraint
        AND (ns.nspname IS NULL OR (ns.nspname NOT IN ('pg_catalog', 'information_schema')
                                    AND ns.nspname NOT LIKE 'pg_toast%%'
                                    AND ns.nspname NOT LIKE 'pg_temp%%'))
    
"""


def _postgres_dependencies(
    conn: Any,
    *,
    object_type: str,
    schema: str,
    name: str,
    object_oid: int | None,
    table: str = "",
    signature: str = "",
) -> list[dict[str, str]] | None:
    """Return what one PostgreSQL object depends on, or None where that is not available.

    ``[]`` is known empty: the catalogue was consulted for the object and for the rows that are
    its own, and held no dependency on an object the inventory lists. None is not empty: it is
    returned for a kind the provider has no source for, for an object the catalogue does not
    find, and for an object the catalogue records a dependency of that the inventory cannot
    state as an object it lists (an extension's member, an overloaded routine, a standalone
    index) -- a partial answer is never given as the whole of it. A sequence's own ownership by
    a column is not one: the sequence's DDL states no owner, and the column's default is what
    names the sequence.

    A routine states the edges the catalogue records. Names inside a text body are not
    recorded and are not claimed absent, so a script of such routines is restored with
    ``check_function_bodies = off``, as a native dump is.
    """
    source = _DEPENDENCY_ROOTS.get(object_type)
    if source is None:
        return None
    root_class, root, extra = source
    statement = _DEPENDENCIES_STATEMENT.format(
        root=root, root_class=root_class, extra=extra,
    )
    cursor = conn.cursor()
    try:
        cursor.execute(statement, {
            "schema": schema, "name": name, "table": table, "oid": object_oid,
            "signature": signature, "skip_owner": object_type == "sequences",
        })
        rows = cursor.fetchall()
    finally:
        cursor.close()
    if not any(row[0] == "owner" for row in rows):
        return None
    if any(row[0] == "unresolved" for row in rows):
        return None
    found = {(str(row[1]), str(row[2]), str(row[3])) for row in rows if row[0] == "resolved"}
    return [
        {"object_type": kind, "schema": schema_name, "name": object_name}
        for kind, schema_name, object_name in sorted(found)
    ]


# ---------------------------------------------------------------------------
# Paging
#
# A page of a reader's own query, with the size of the whole result beside it.
# Everything dialect-specific about that lives here: whether a statement can be
# paged at all, how a page is cut, how the count is taken, and the snapshot the
# two share. DBAdapter only dispatches.
# ---------------------------------------------------------------------------

#: The page a caller gets when it names no size, and the largest it may name.
#: Bounds follow rey_lib.logs.file_hierarchy, which established this shape: a
#: page size taken on trust is an unbounded read wearing a parameter.
_DEFAULT_PAGE_ROWS = 100
_MAX_PAGE_ROWS = 500

#: The count and the page must describe one state. READ COMMITTED takes a fresh
#: snapshot per statement, so a transaction at that level would buy nothing --
#: the two statements would still see different data. REPEATABLE READ fixes the
#: snapshot for the whole transaction, which is the guarantee being offered.
_PAGE_ISOLATION = "REPEATABLE READ"

#: What the wrapped query is called. Named rather than anonymous so a column
#: reference in a filter or an order is unambiguous.
_PAGE_ALIAS = "rey_page"

#: Filter operators, by the name the caller uses. A value is always bound; only
#: the operator and the identifier are written into the statement, and the
#: operator can only be one of these.
_FILTER_OPERATORS: dict[str, str] = {
    "equals": "{column} = %s",
    "notEquals": "{column} <> %s",
    "contains": "{column}::text ILIKE '%%' || %s || '%%'",
    "notContains": "{column}::text NOT ILIKE '%%' || %s || '%%'",
    "startsWith": "{column}::text ILIKE %s || '%%'",
    "endsWith": "{column}::text ILIKE '%%' || %s",
    "gt": "{column} > %s",
    "gte": "{column} >= %s",
    "lt": "{column} < %s",
    "lte": "{column} <= %s",
}


#: The statement that supplies each kind's definition, and the parts of its identity it is
#: bound with, in order (#3040). One entry for each catalog shape's kinds, answered by one
#: reader: the statements compose from the catalog and every name is a parameter.
_NATIVE_DEFINITIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "materialized_views": (
        r"""
        SELECT 'CREATE MATERIALIZED VIEW ' || quote_ident(n.nspname) || '.'
                   || quote_ident(c.relname)
               || CASE WHEN am.amname <> 'heap' THEN ' USING ' || quote_ident(am.amname)
                       ELSE '' END
               || CASE WHEN c.reloptions IS NOT NULL
                       THEN ' WITH (' || array_to_string(c.reloptions, ', ') || ')'
                       ELSE '' END
               || CASE WHEN c.reltablespace <> 0
                       THEN ' TABLESPACE ' || quote_ident(t.spcname) ELSE '' END
               || ' AS' || chr(10) || regexp_replace(pg_get_viewdef(c.oid, true), ';\s*$', '')
               || chr(10) || CASE WHEN c.relispopulated THEN 'WITH DATA' ELSE 'WITH NO DATA' END
               || ';'
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_am am ON am.oid = c.relam
        LEFT JOIN pg_tablespace t ON t.oid = c.reltablespace
        WHERE c.relkind = 'm' AND n.nspname = %s AND c.relname = %s
        """,
        ("schema", "name"),
    ),
    "rules": (
        """
        SELECT pg_get_ruledef(r.oid, true)
        FROM pg_rewrite r
        JOIN pg_class c ON c.oid = r.ev_class
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relname = %s AND r.rulename = %s
        """,
        ("schema", "table", "name"),
    ),
    "policies": (
        """
        WITH grantees AS (
            SELECT p.oid AS policy_oid,
                   string_agg(
                       CASE WHEN g.role_oid = 0 THEN 'PUBLIC' ELSE quote_ident(r.rolname) END,
                       ', ' ORDER BY g.position
                   ) AS names
            FROM pg_policy p
            CROSS JOIN LATERAL unnest(p.polroles) WITH ORDINALITY AS g(role_oid, position)
            LEFT JOIN pg_roles r ON r.oid = g.role_oid
            GROUP BY p.oid
        )
        SELECT 'CREATE POLICY ' || quote_ident(p.polname) || ' ON ' || quote_ident(n.nspname)
                   || '.' || quote_ident(c.relname)
               || ' AS ' || CASE WHEN p.polpermissive THEN 'PERMISSIVE' ELSE 'RESTRICTIVE' END
               || ' FOR ' || CASE p.polcmd WHEN 'r' THEN 'SELECT' WHEN 'a' THEN 'INSERT'
                                           WHEN 'w' THEN 'UPDATE' WHEN 'd' THEN 'DELETE'
                                           ELSE 'ALL' END
               || ' TO ' || COALESCE(g.names, 'PUBLIC')
               || COALESCE(chr(10) || '    USING (' || pg_get_expr(p.polqual, p.polrelid)
                           || ')', '')
               || COALESCE(chr(10) || '    WITH CHECK (' || pg_get_expr(p.polwithcheck,
                                                                        p.polrelid) || ')', '')
               || ';'
        FROM pg_policy p
        JOIN pg_class c ON c.oid = p.polrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN grantees g ON g.policy_oid = p.oid
        WHERE n.nspname = %s AND c.relname = %s AND p.polname = %s
        """,
        ("schema", "table", "name"),
    ),
    "extended_statistics": (
        """
        SELECT pg_get_statisticsobjdef(s.oid) || ';'
        FROM pg_statistic_ext s
        JOIN pg_namespace n ON n.oid = s.stxnamespace
        WHERE n.nspname = %s AND s.stxname = %s
        """,
        ("schema", "name"),
    ),
    "extensions": (
        """
        SELECT 'CREATE EXTENSION IF NOT EXISTS ' || quote_ident(e.extname)
               || ' WITH SCHEMA ' || quote_ident(n.nspname)
               || ' VERSION ' || quote_literal(e.extversion) || ';'
        FROM pg_extension e
        JOIN pg_namespace n ON n.oid = e.extnamespace
        WHERE e.extname = %s
        """,
        ("name",),
    ),
    "collations": (
        """
        SELECT 'CREATE COLLATION ' || quote_ident(n.nspname) || '.' || quote_ident(c.collname)
               || ' (provider = '
               || CASE c.collprovider WHEN 'i' THEN 'icu' WHEN 'b' THEN 'builtin' ELSE 'libc' END
               || CASE WHEN c.collprovider IN ('i', 'b')
                       THEN ', locale = ' || quote_literal(c.colllocale)
                       WHEN c.collcollate = c.collctype
                       THEN ', locale = ' || quote_literal(c.collcollate)
                       ELSE ', lc_collate = ' || quote_literal(c.collcollate)
                            || ', lc_ctype = ' || quote_literal(c.collctype) END
               || CASE WHEN c.collisdeterministic THEN '' ELSE ', deterministic = false' END
               || CASE WHEN c.collicurules IS NULL THEN ''
                       ELSE ', rules = ' || quote_literal(c.collicurules) END
               || ');'
        FROM pg_collation c
        JOIN pg_namespace n ON n.oid = c.collnamespace
        WHERE n.nspname = %s AND c.collname = %s
        """,
        ("schema", "name"),
    ),
    "conversions": (
        """
        SELECT 'CREATE ' || CASE WHEN c.condefault THEN 'DEFAULT ' ELSE '' END
               || 'CONVERSION ' || quote_ident(n.nspname) || '.' || quote_ident(c.conname)
               || ' FOR ' || quote_literal(pg_encoding_to_char(c.conforencoding))
               || ' TO ' || quote_literal(pg_encoding_to_char(c.contoencoding))
               || ' FROM ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = c.conproc::oid) || ';'
        FROM pg_conversion c
        JOIN pg_namespace n ON n.oid = c.connamespace
        WHERE n.nspname = %s AND c.conname = %s
        """,
        ("schema", "name"),
    ),
    "aggregates": (
        """
        SELECT 'CREATE AGGREGATE ' || quote_ident(n.nspname) || '.' || quote_ident(p.proname)
               || ' (' || pg_get_function_arguments(p.oid) || ') ('
               || chr(10) || '    SFUNC = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = a.aggtransfn::oid)
               || ',' || chr(10) || '    STYPE = ' || format_type(a.aggtranstype, NULL)
               || CASE WHEN a.aggtransspace = 0 THEN ''
                       ELSE ',' || chr(10) || '    SSPACE = ' || a.aggtransspace END
               || CASE WHEN a.aggfinalfn::oid = 0 THEN ''
                       ELSE ',' || chr(10) || '    FINALFUNC = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = a.aggfinalfn::oid) END
               || CASE WHEN a.aggfinalextra THEN ',' || chr(10) || '    FINALFUNC_EXTRA'
                       ELSE '' END
               || CASE WHEN a.aggfinalfn::oid <> 0
                            AND a.aggfinalmodify <> CASE WHEN a.aggkind = 'n' THEN 'r' ELSE 'w' END
                       THEN ',' || chr(10) || '    FINALFUNC_MODIFY = '
                            || CASE a.aggfinalmodify WHEN 'r' THEN 'READ_ONLY'
                                                     WHEN 's' THEN 'SHAREABLE'
                                                     ELSE 'READ_WRITE' END
                       ELSE '' END
               || CASE WHEN a.aggcombinefn::oid = 0 THEN ''
                       ELSE ',' || chr(10) || '    COMBINEFUNC = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = a.aggcombinefn::oid) END
               || CASE WHEN a.aggserialfn::oid = 0 THEN ''
                       ELSE ',' || chr(10) || '    SERIALFUNC = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = a.aggserialfn::oid) END
               || CASE WHEN a.aggdeserialfn::oid = 0 THEN ''
                       ELSE ',' || chr(10) || '    DESERIALFUNC = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = a.aggdeserialfn::oid) END
               || CASE WHEN a.agginitval IS NULL THEN ''
                       ELSE ',' || chr(10) || '    INITCOND = ' || quote_literal(a.agginitval) END
               || CASE WHEN a.aggmtransfn::oid = 0 THEN ''
                       ELSE ',' || chr(10) || '    MSFUNC = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = a.aggmtransfn::oid) END
               || CASE WHEN a.aggminvtransfn::oid = 0 THEN ''
                       ELSE ',' || chr(10) || '    MINVFUNC = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = a.aggminvtransfn::oid) END
               || CASE WHEN a.aggmtranstype = 0 THEN ''
                       ELSE ',' || chr(10) || '    MSTYPE = ' || format_type(a.aggmtranstype, NULL)
                  END
               || CASE WHEN a.aggmtransspace = 0 THEN ''
                       ELSE ',' || chr(10) || '    MSSPACE = ' || a.aggmtransspace END
               || CASE WHEN a.aggmfinalfn::oid = 0 THEN ''
                       ELSE ',' || chr(10) || '    MFINALFUNC = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = a.aggmfinalfn::oid) END
               || CASE WHEN a.aggmfinalextra THEN ',' || chr(10) || '    MFINALFUNC_EXTRA'
                       ELSE '' END
               || CASE WHEN a.aggmfinalfn::oid <> 0 AND a.aggmfinalmodify <> 'r'
                       THEN ',' || chr(10) || '    MFINALFUNC_MODIFY = '
                            || CASE a.aggmfinalmodify WHEN 's' THEN 'SHAREABLE'
                                                      ELSE 'READ_WRITE' END
                       ELSE '' END
               || CASE WHEN a.aggminitval IS NULL THEN ''
                       ELSE ',' || chr(10) || '    MINITCOND = ' || quote_literal(a.aggminitval)
                  END
               || CASE WHEN a.aggsortop = 0 THEN ''
                       ELSE ',' || chr(10) || '    SORTOP = '
                            || (SELECT 'OPERATOR(' || quote_ident(opn.nspname) || '.'
                                       || o.oprname || ')'
                                FROM pg_operator o
                                JOIN pg_namespace opn ON opn.oid = o.oprnamespace
                                WHERE o.oid = a.aggsortop) END
               || CASE p.proparallel WHEN 's' THEN ',' || chr(10) || '    PARALLEL = SAFE'
                                     WHEN 'r' THEN ',' || chr(10) || '    PARALLEL = RESTRICTED'
                                     ELSE '' END
               || CASE WHEN a.aggkind = 'h' THEN ',' || chr(10) || '    HYPOTHETICAL'
                       ELSE '' END
               || chr(10) || ');'
        FROM pg_aggregate a
        JOIN pg_proc p ON p.oid = a.aggfnoid
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = %s AND p.proname = %s
            AND pg_get_function_identity_arguments(p.oid) = %s
        """,
        ("schema", "name", "signature"),
    ),
    "languages": (
        """
        SELECT 'CREATE ' || CASE WHEN l.lanpltrusted THEN 'TRUSTED ' ELSE '' END
               || 'LANGUAGE ' || quote_ident(l.lanname)
               || CASE WHEN l.lanplcallfoid = 0 THEN ''
                       ELSE ' HANDLER ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = l.lanplcallfoid) END
               || CASE WHEN l.laninline = 0 THEN ''
                       ELSE ' INLINE ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = l.laninline) END
               || CASE WHEN l.lanvalidator = 0 THEN ''
                       ELSE ' VALIDATOR ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = l.lanvalidator) END
               || ';'
        FROM pg_language l
        WHERE l.lanname = %s
        """,
        ("name",),
    ),
    "access_methods": (
        """
        SELECT 'CREATE ACCESS METHOD ' || quote_ident(a.amname) || ' TYPE '
               || CASE a.amtype WHEN 't' THEN 'TABLE' ELSE 'INDEX' END
               || ' HANDLER ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = a.amhandler::oid) || ';'
        FROM pg_am a
        WHERE a.amname = %s
        """,
        ("name",),
    ),
    "event_triggers": (
        """
        SELECT 'CREATE EVENT TRIGGER ' || quote_ident(t.evtname) || ' ON ' || t.evtevent
               || CASE WHEN t.evttags IS NULL THEN ''
                       ELSE ' WHEN TAG IN ('
                            || (SELECT string_agg(quote_literal(u.tag), ', ' ORDER BY u.ord)
                                FROM unnest(t.evttags) WITH ORDINALITY AS u(tag, ord)) || ')' END
               || ' EXECUTE FUNCTION ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = t.evtfoid) || '();'
               || CASE t.evtenabled
                       WHEN 'D' THEN chr(10) || 'ALTER EVENT TRIGGER ' || quote_ident(t.evtname)
                                     || ' DISABLE;'
                       WHEN 'R' THEN chr(10) || 'ALTER EVENT TRIGGER ' || quote_ident(t.evtname)
                                     || ' ENABLE REPLICA;'
                       WHEN 'A' THEN chr(10) || 'ALTER EVENT TRIGGER ' || quote_ident(t.evtname)
                                     || ' ENABLE ALWAYS;'
                       ELSE '' END
        FROM pg_event_trigger t
        WHERE t.evtname = %s
        """,
        ("name",),
    ),
    "text_search_dictionaries": (
        """
        SELECT 'CREATE TEXT SEARCH DICTIONARY ' || quote_ident(n.nspname) || '.'
               || quote_ident(d.dictname) || ' (TEMPLATE = '
               || (SELECT quote_ident(tn.nspname) || '.' || quote_ident(t.tmplname)
                   FROM pg_ts_template t
                   JOIN pg_namespace tn ON tn.oid = t.tmplnamespace
                   WHERE t.oid = d.dicttemplate)
               || CASE WHEN d.dictinitoption IS NULL THEN '' ELSE ', ' || d.dictinitoption END
               || ');'
        FROM pg_ts_dict d
        JOIN pg_namespace n ON n.oid = d.dictnamespace
        WHERE n.nspname = %s AND d.dictname = %s
        """,
        ("schema", "name"),
    ),
    "text_search_parsers": (
        """
        SELECT 'CREATE TEXT SEARCH PARSER ' || quote_ident(n.nspname) || '.'
               || quote_ident(p.prsname)
               || ' (START = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = p.prsstart::oid)
               || ', GETTOKEN = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = p.prstoken::oid)
               || ', END = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = p.prsend::oid)
               || ', LEXTYPES = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = p.prslextype::oid)
               || CASE WHEN p.prsheadline::oid = 0 THEN ''
                       ELSE ', HEADLINE = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = p.prsheadline::oid) END
               || ');'
        FROM pg_ts_parser p
        JOIN pg_namespace n ON n.oid = p.prsnamespace
        WHERE n.nspname = %s AND p.prsname = %s
        """,
        ("schema", "name"),
    ),
    "text_search_templates": (
        """
        SELECT 'CREATE TEXT SEARCH TEMPLATE ' || quote_ident(n.nspname) || '.'
               || quote_ident(t.tmplname) || ' ('
               || CASE WHEN t.tmplinit::oid = 0 THEN ''
                       ELSE 'INIT = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = t.tmplinit::oid) || ', ' END
               || 'LEXIZE = ' || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(pr.proname)
            FROM pg_proc pr JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            WHERE pr.oid = t.tmpllexize::oid) || ');'
        FROM pg_ts_template t
        JOIN pg_namespace n ON n.oid = t.tmplnamespace
        WHERE n.nspname = %s AND t.tmplname = %s
        """,
        ("schema", "name"),
    ),
    "text_search_configurations": (
        """
        WITH cfg AS (
            SELECT c.oid AS cfg_oid, c.cfgparser, n.nspname, c.cfgname
            FROM pg_ts_config c
            JOIN pg_namespace n ON n.oid = c.cfgnamespace
            WHERE n.nspname = %s AND c.cfgname = %s
        ), per_token AS (
            SELECT m.maptokentype,
                   string_agg(quote_ident(dn.nspname) || '.' || quote_ident(d.dictname), ', '
                              ORDER BY m.mapseqno) AS dictionaries
            FROM pg_ts_config_map m
            JOIN pg_ts_dict d ON d.oid = m.mapdict
            JOIN pg_namespace dn ON dn.oid = d.dictnamespace
            JOIN cfg ON cfg.cfg_oid = m.mapcfg
            GROUP BY m.maptokentype
        ), per_dictionaries AS (
            SELECT t.dictionaries, string_agg(tt.alias, ', ' ORDER BY tt.alias) AS tokens
            FROM per_token t
            JOIN cfg ON true
            JOIN LATERAL ts_token_type(cfg.cfgparser) tt ON tt.tokid = t.maptokentype
            GROUP BY t.dictionaries
        )
        SELECT 'CREATE TEXT SEARCH CONFIGURATION ' || quote_ident(cfg.nspname) || '.'
               || quote_ident(cfg.cfgname) || ' (PARSER = '
               || (SELECT quote_ident(pn.nspname) || '.' || quote_ident(p.prsname)
                   FROM pg_ts_parser p
                   JOIN pg_namespace pn ON pn.oid = p.prsnamespace
                   WHERE p.oid = cfg.cfgparser) || ');'
               || COALESCE((SELECT string_agg(
                                chr(10) || 'ALTER TEXT SEARCH CONFIGURATION '
                                || quote_ident(cfg.nspname) || '.' || quote_ident(cfg.cfgname)
                                || ' ADD MAPPING FOR ' || per_dictionaries.tokens
                                || ' WITH ' || per_dictionaries.dictionaries
                                || ';', '' ORDER BY per_dictionaries.tokens)
                            FROM per_dictionaries), '')
        FROM cfg
        """,
        ("schema", "name"),
    ),
}


def object_native_definition(conn: Any, kind: str, parts: dict[str, str]) -> str:
    """What PostgreSQL's catalog says of one object of this kind, by its identity's parts.

    The statement the catalog supplies, retrieved and not generated here beyond what the
    catalog composes (the server's own quoting of every name). Empty when the catalog holds no
    such object; the database object that asked turns that into its own refusal.

    Raises:
        UnsupportedDatabaseCapabilityError: When PostgreSQL has no definition stated for the
            kind: nothing is guessed for what it cannot say.
    """
    stated = _NATIVE_DEFINITIONS.get(kind)
    if stated is None:
        raise UnsupportedDatabaseCapabilityError(
            f"postgres: no native definition is stated for a '{kind}'.")
    statement, names = stated
    cursor = conn.cursor()
    try:
        cursor.execute(statement, [str(parts.get(name) or "") for name in names])
        row = cursor.fetchone()
    finally:
        cursor.close()
    return str(row[0]) if row and row[0] is not None else ""


def quote_identifier(name: str) -> str:
    """Return one identifier, quoted so any column name is safe to write.

    A result column may be called anything a query chose to call it, including
    a keyword or a name with a quote in it. Doubling the quote is what makes
    this total rather than a pattern that rejects legitimate names.
    """
    return '"' + str(name).replace('"', '""') + '"'


def fetch_rows(conn: Any, sql_text: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """Run one read query with named ``:name`` parameters and return its rows.

    A connector primitive: the statement is the caller's, and binding is this
    driver's -- SQLAlchemy binds ``:name`` itself. It does NOT commit.

    Raises:
        DatabaseError: If the query fails.
    """
    from rey_lib.db._sqlalchemy import core_connection
    from sqlalchemy import text

    try:
        result = core_connection(conn).execute(text(sql_text), dict(params))
        return [dict(row) for row in result.mappings()]
    except Exception as exc:
        raise DatabaseError(f"fetch_rows failed: {_reason(exc)}") from None


def schema_metadata(
    conn: Any, schema: str, *, database_name: str = "",
    table: str = "",
) -> dict[str, Any]:
    """The schema's structure facts, in the shape every provider answers (backlog 725).

    ``database_name`` is accepted and not used: a PostgreSQL connection reads only its own database
    (backlog 727; SQL Server's reads use it).

    A metadata primitive: tables with their keys, indexes and constraints, and
    views, by name -- read through the SQLAlchemy inspector. No column facts
    and no view definitions; DatabaseSchema.read builds the objects.
    """
    from rey_lib.db._sqlalchemy import inspect_schema_structure  # noqa: PLC0415

    return inspect_schema_structure(conn, schema, **({"table": table} if table else {}))


def table_exists(conn: Any, catalog: str, schema: str, table: str) -> bool:
    """Whether information_schema.tables holds a row for this schema and name.

    A metadata primitive (backlog 698): the provider's catalog answer only --
    what "exists" means is DatabaseTable's. ``catalog`` takes no part here.
    """
    return bool(fetch_rows(
        conn,
        "SELECT 1 AS present FROM information_schema.tables "
        "WHERE table_schema = :schema AND table_name = :table",
        {"schema": schema, "table": table},
    ))


def view_native_definition(conn: Any, schema: str, view: str) -> str:
    """The view's SELECT body as PostgreSQL reports it (``pg_get_viewdef``).

    A metadata primitive (backlog 698): the server's fact only -- PostgreSQL
    supplies the body, not a statement; turning it into DDL is DatabaseView's.
    Empty when there is no such view.
    """
    rows = fetch_rows(
        conn,
        "SELECT pg_get_viewdef(c.oid, true) AS definition "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = :schema AND c.relname = :view",
        {"schema": schema, "view": view},
    )
    return str((rows[0] if rows else {}).get("definition") or "")


def table_column_catalog(
    conn: Any, schema: str, table: str, *, database_name: str = "",
) -> list[dict[str, Any]] | None:
    """One table's columns as PostgreSQL's catalog states them, in ordinal order.

    ``database_name`` is accepted and not used: a PostgreSQL connection reads only its own database
    (backlog 727; SQL Server's reads use it).

    A metadata primitive: what the server says, not DDL. Read from
    ``pg_attribute`` rather than ``information_schema.columns``, which is
    filtered by the connecting role's privileges; ``format_type`` gives each
    column's exact type with its modifiers. ``None`` when the catalog returns no
    column: the relation is absent, or has none -- PostgreSQL allows a table with no
    column, and this read does not tell that from an absent one, so the columns are
    not available, which is not the same as there being none (#3040).

    An identity column has no default: what it is generated by is
    ``attidentity`` (backlog 911). ``identity`` is ``always``, ``by_default``
    or None; ``identity_options_default`` says whether its sequence's options
    are the ones a bare GENERATED ... AS IDENTITY creates -- the sequence's
    type is the column's, start, increment and minimum 1, maximum the type's
    largest value, cache 1, no cycle -- and is None for a column with none.

    Returns:
        ``{"name", "type", "default", "nullable", "identity",
        "identity_options_default"}`` per column.
    """
    rows = fetch_rows(
        conn,
        "SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type, "
        "pg_get_expr(ad.adbin, ad.adrelid) AS default_value, NOT a.attnotnull AS nullable, "
        "a.attidentity AS identity_kind, "
        "(s.seqtypid = a.atttypid AND s.seqstart = 1 AND s.seqincrement = 1 "
        "AND s.seqmin = 1 AND s.seqmax = CASE s.seqtypid "
        "WHEN 'int2'::regtype THEN 32767 WHEN 'int4'::regtype THEN 2147483647 "
        "ELSE 9223372036854775807 END "
        "AND s.seqcache = 1 AND NOT s.seqcycle) AS identity_options_default "
        "FROM pg_attribute a "
        "JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum "
        "LEFT JOIN pg_depend d ON d.refclassid = 'pg_class'::regclass "
        "AND d.refobjid = a.attrelid AND d.refobjsubid = a.attnum "
        "AND d.classid = 'pg_class'::regclass AND d.deptype = 'i' "
        "LEFT JOIN pg_sequence s ON s.seqrelid = d.objid "
        "WHERE n.nspname = :schema AND c.relname = :table "
        "AND a.attnum > 0 AND NOT a.attisdropped "
        "ORDER BY a.attnum",
        {"schema": schema, "table": table},
    )
    if not rows:
        return None
    return [
        {"name": str(row["name"]), "type": str(row["type"]),
         "default": row["default_value"], "nullable": bool(row["nullable"]),
         "identity": _IDENTITY_KINDS.get(str(row["identity_kind"] or "")),
         "identity_options_default": (
             None if row["identity_options_default"] is None
             else bool(row["identity_options_default"])
         )}
        for row in rows
    ]


#: What PostgreSQL's ``attidentity`` letter means; an empty one is no identity.
_IDENTITY_KINDS: dict[str, str] = {"a": "always", "d": "by_default"}


# PostgreSQL's constraint kinds, in Rey's words. Any other is carried as its
# own letter: it has no Rey owner beyond DatabaseConstraint's native form.
_CONSTRAINT_KIND: dict[str, str] = {
    "p": "primary_key", "f": "foreign_key", "u": "unique", "c": "check", "x": "exclusion",
}


def constraint_catalog(
    conn: Any, schema: str, table: str, name: str, *, database_name: str = "",
) -> dict[str, Any]:
    """One constraint on one table as PostgreSQL's catalog states it.

    ``database_name`` is accepted and not used: a PostgreSQL connection reads only its own database
    (backlog 727; SQL Server's reads use it).

    A metadata primitive: what the server says, not DDL. Columns and the
    columns they reference in key order. Empty when the table has no such
    constraint.

    Returns:
        ``{"kind", "columns", "referenced_schema", "referenced_table",
        "referenced_columns", "check"}``.
    """
    rows = fetch_rows(
        conn,
        "SELECT con.contype AS contype, a.attname AS column_name, "
        "rn.nspname AS referenced_schema, rt.relname AS referenced_table, "
        "ra.attname AS referenced_column, pg_get_expr(con.conbin, con.conrelid) AS check_clause "
        "FROM pg_constraint con "
        "JOIN pg_class tbl ON tbl.oid = con.conrelid "
        "JOIN pg_namespace n ON n.oid = tbl.relnamespace "
        "LEFT JOIN LATERAL unnest(con.conkey, con.confkey) "
        "WITH ORDINALITY AS k(attnum, fattnum, ord) ON true "
        "LEFT JOIN pg_attribute a ON a.attrelid = tbl.oid AND a.attnum = k.attnum "
        "LEFT JOIN pg_class rt ON rt.oid = con.confrelid "
        "LEFT JOIN pg_namespace rn ON rn.oid = rt.relnamespace "
        "LEFT JOIN pg_attribute ra ON ra.attrelid = con.confrelid AND ra.attnum = k.fattnum "
        "WHERE n.nspname = :schema AND tbl.relname = :table AND con.conname = :name "
        "ORDER BY k.ord",
        {"schema": schema, "table": table, "name": name},
    )
    if not rows:
        return {}
    first = rows[0]
    return {
        "kind": _CONSTRAINT_KIND.get(str(first["contype"]), str(first["contype"])),
        "columns": [str(row["column_name"]) for row in rows if row["column_name"] is not None],
        "referenced_schema": str(first["referenced_schema"] or ""),
        "referenced_table": str(first["referenced_table"] or ""),
        "referenced_columns": [
            str(row["referenced_column"]) for row in rows if row["referenced_column"] is not None
        ],
        "check": first["check_clause"],
    }


# PostgreSQL's user-defined type kinds this lists, in Rey's words.
_USER_TYPE_KIND: dict[str, str] = {"e": "enum", "d": "domain"}


def user_type_catalog(conn: Any, schema: str, name: str) -> dict[str, Any]:
    """One enum or domain as PostgreSQL's catalog states it.

    A metadata primitive: what the server says, not DDL. A domain's base type
    is ``format_type`` of it, modifiers included; an enum's labels are in
    their sort order. Empty when there is no such type.

    Returns:
        ``{"kind", "base_type", "default", "not_null", "labels"}``.
    """
    rows = fetch_rows(
        conn,
        "SELECT t.typtype AS typtype, format_type(t.typbasetype, t.typtypmod) AS base_type, "
        "t.typnotnull AS not_null, pg_get_expr(t.typdefaultbin, 0) AS default_value "
        "FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
        "WHERE n.nspname = :schema AND t.typname = :name",
        {"schema": schema, "name": name},
    )
    if not rows:
        return {}
    row = rows[0]
    typtype = str(row["typtype"])
    labels: list[str] = []
    if typtype == "e":
        labels = [str(label["enumlabel"]) for label in fetch_rows(
            conn,
            "SELECT e.enumlabel AS enumlabel FROM pg_enum e "
            "JOIN pg_type t ON t.oid = e.enumtypid "
            "JOIN pg_namespace n ON n.oid = t.typnamespace "
            "WHERE n.nspname = :schema AND t.typname = :name ORDER BY e.enumsortorder",
            {"schema": schema, "name": name},
        )]
    return {
        "kind": _USER_TYPE_KIND.get(typtype, typtype),
        "base_type": str(row["base_type"]),
        "default": row["default_value"],
        "not_null": bool(row["not_null"]),
        "labels": labels,
    }


def sequence_catalog(conn: Any, schema: str, name: str) -> dict[str, Any]:
    """One sequence as PostgreSQL's catalog states it.

    A metadata primitive: what the server says, not DDL. Empty when there is
    no such sequence. Read from ``pg_sequence`` rather than
    ``information_schema.sequences``, which shows only what the reading role
    owns or holds privileges on: the listing reads ``pg_class``, so the
    reader must see every sequence the listing names (backlogs 760, 911).

    Returns:
        ``{"start", "increment", "minimum", "maximum", "cycle"}``.
    """
    rows = fetch_rows(
        conn,
        "SELECT s.seqstart AS start_value, s.seqincrement AS increment, "
        "s.seqmin AS minimum_value, s.seqmax AS maximum_value, "
        "s.seqcycle AS cycle_option "
        "FROM pg_sequence s "
        "JOIN pg_class c ON c.oid = s.seqrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = :schema AND c.relname = :name",
        {"schema": schema, "name": name},
    )
    if not rows:
        return {}
    row = rows[0]
    return {
        "start": row["start_value"], "increment": row["increment"],
        "minimum": row["minimum_value"], "maximum": row["maximum_value"],
        "cycle": bool(row["cycle_option"]),
    }


def sequence_definition(conn: Any, schema: str, name: str) -> str:
    """One sequence's definition, composed from what PostgreSQL's catalog states of it.

    Made where it is not already there. Empty when the catalog holds no such sequence.
    """
    catalog = sequence_catalog(conn, schema, name)
    if not catalog:
        return ""
    qualified = f"{quote_identifier(schema)}.{quote_identifier(name)}"
    return (
        f"CREATE SEQUENCE IF NOT EXISTS {qualified} START WITH {catalog['start']} "
        f"INCREMENT BY {catalog['increment']} "
        f"MINVALUE {catalog['minimum']} MAXVALUE {catalog['maximum']} "
        f"{'CYCLE' if catalog['cycle'] else 'NO CYCLE'};"
    )


def user_type_definition(conn: Any, schema: str, name: str, catalog: dict[str, Any]) -> str:
    """One enum's or domain's definition, composed from what ``user_type_catalog`` states.

    Raises:
        DatabaseError: When the type is of a kind PostgreSQL's types are not stated as here.
    """
    qualified = f"{quote_identifier(schema)}.{quote_identifier(name)}"
    kind = str(catalog["kind"])
    if kind == "enum":
        labels = ", ".join(
            "'" + str(label).replace("'", "''") + "'" for label in catalog["labels"]
        )
        return f"CREATE TYPE {qualified} AS ENUM ({labels});"
    if kind == "domain":
        default = f" DEFAULT {catalog['default']}" if catalog["default"] is not None else ""
        not_null = " NOT NULL" if catalog["not_null"] else ""
        return f"CREATE DOMAIN {qualified} AS {catalog['base_type']}{default}{not_null};"
    raise DatabaseError(f"type {schema}.{name} is a {kind}, which is not stated for PostgreSQL")


def replace_table_plan(
    conn: Any, *, table: str, source: str, name: str, retired: str, local_source: str,
    staging_catalog: str, new_name: str,
) -> tuple[str, list[str], list[str]]:
    """The statements that put ``source`` in the place of ``table``, as PostgreSQL does it.

    Returns ``(mode, statements, follow_ups)``; ``mode`` ``"each"`` runs the statements one
    by one. PostgreSQL drops and renames inside one block, so the swap is atomic.
    """
    swap = f"DO $rey$ BEGIN DROP TABLE {table}; ALTER TABLE {source} RENAME TO {name}; END $rey$"
    return "each", [swap], []


def schema_definition(conn: Any, schema: str) -> str:
    """One schema's own definition: made where it is not already there."""
    return f"CREATE SCHEMA IF NOT EXISTS {quote_identifier(schema)};"


def stored_source_definition(conn: Any, definition: str) -> str:
    """A routine's or trigger's stored source, ended with a semicolon as PostgreSQL's script is."""
    return definition if definition.endswith(";") else definition + ";"


# What a table's creation statement creates besides the table, as PostgreSQL states it.
_CREATION_INCLUDES: dict[str, bool] = {"constraints": False, "indexes": False}


def table_creation_includes(conn: Any, what: str) -> bool:
    """Whether a table's creation also creates its ``constraints`` or ``indexes``.

    Raises:
        DatabaseError: When ``what`` is neither.
    """
    if what not in _CREATION_INCLUDES:
        raise DatabaseError(
            f"whether a postgres table's creation includes its {what} is not stated")
    return _CREATION_INCLUDES[what]


def commits_table_ddl(conn: Any) -> bool:
    """Whether a table's DDL commits as it runs: PostgreSQL's is transactional, so it does not."""
    return False


def widen_column_statement(conn: Any, table: str, column: str, new_type: str) -> str:
    """The statement that changes one column of ``table`` to a wider type, in PostgreSQL's form."""
    return f"ALTER TABLE {table} ALTER COLUMN {quote_identifier(column)} TYPE {new_type}"


def create_table_statement(conn: Any, table: str, listed: str) -> str:
    """The statement that creates ``table`` from its column lines, one tab-indented each.

    The head is written by SQLAlchemy's table-creation construct, as every provider that rule
    147 does not exempt states it.
    """
    from rey_lib.db._sqlalchemy import table_statement_head  # noqa: PLC0415

    return f"{table_statement_head(table)} (\n\t{listed}\n)"


def drop_table_statement(conn: Any, table: str) -> str:
    """The statement that drops ``table`` itself, with no CASCADE."""
    return f"DROP TABLE {table}"


def delete_rows_statement(conn: Any, table: str) -> str:
    """The statement that removes every row of ``table``, written by SQLAlchemy's construct."""
    from rey_lib.db._sqlalchemy import delete_statement  # noqa: PLC0415

    return delete_statement(table)


def open_statement(conn: Any, relation: str, columns: list[str]) -> str:
    """The statement that opens a relation: on every column, or on those named, one a line."""
    if not columns:
        return f"SELECT * FROM {relation};"
    listed = ",\n    ".join(columns)
    return f"SELECT\n    {listed}\nFROM {relation};"


def column_states_null(conn: Any) -> bool:
    """Whether a nullable column's definition says NULL: PostgreSQL's does."""
    return True


#: The clause that states each identity a column carries, in PostgreSQL's own syntax.
_IDENTITY_CLAUSES: dict[str, str] = {
    "always": "GENERATED ALWAYS AS IDENTITY",
    "by_default": "GENERATED BY DEFAULT AS IDENTITY",
}


def identity_clause(conn: Any, identity: str) -> str:
    """The clause that states how an identity column is generated: ``always`` or ``by_default``.

    The column keeps which identity it has; the grammar that states it is this provider's.

    Raises:
        DatabaseError: For an identity this provider has no clause for.
    """
    if identity not in _IDENTITY_CLAUSES:
        raise DatabaseError(f"postgres_utils: no GENERATED clause for identity '{identity}'")
    return _IDENTITY_CLAUSES[identity]


def view_definition(conn: Any, schema: str, view: str) -> str:
    """One view's own DDL: its creation around the body the server reports.

    The server states only the body. The head is written by SQLAlchemy's own view-creation
    construct, as the heads of a table's statements are, so this module holds no SQL text
    (rule 147). That construct came in SQLAlchemy 2.1, above the lower bound of the declared
    range, so it is asked for here and not at import.

    Outstanding limitation (#3040): the declared range is ``sqlalchemy>=2.0.0,<3.0.0``, so on
    SQLAlchemy 2.0.x this refuses and PostgreSQL view DDL is not available; from 2.1 it is.
    This is recorded as a limitation, not as completed coverage.

    Raises:
        UnsupportedDatabaseCapabilityError: When the installed SQLAlchemy has no such construct.
    """
    try:
        from sqlalchemy.schema import CreateView  # noqa: PLC0415
    except ImportError as exc:
        raise UnsupportedDatabaseCapabilityError(
            "postgres view DDL needs SQLAlchemy's CreateView, which the installed SQLAlchemy "
            "does not have (it came in 2.1)") from exc
    from sqlalchemy import literal_column, select  # noqa: PLC0415
    from sqlalchemy.dialects import postgresql  # noqa: PLC0415
    from sqlalchemy.sql import quoted_name  # noqa: PLC0415

    # The construct is given every name quoted, as this provider quotes them, and a placeholder
    # body; what it writes before that body is the head.
    construct = CreateView(
        select(literal_column("0")), quoted_name(view, True),
        schema=quoted_name(schema, True), or_replace=True,
    )
    head = str(construct.compile(dialect=postgresql.dialect())).strip().rsplit(" SELECT 0", 1)[0]
    body = view_native_definition(conn, schema, view)
    return f"{head}\n{body};"


def table_definition(conn: Any, schema: str, table: str, column_definitions: list[str]) -> str:
    """One table's creation composed from its columns' definitions, as PostgreSQL writes it."""
    from rey_lib.db._sqlalchemy import table_statement_head  # noqa: PLC0415

    qualified = f"{quote_identifier(schema)}.{quote_identifier(table)}"
    listed = ",\n".join("    " + one for one in column_definitions)
    return f"{table_statement_head(qualified)} (\n{listed}\n);"


def replace_rows_plan(
    conn: Any, table: str, source: str, listed: str,
) -> tuple[str, list[str], list[str]]:
    """The statements that replace ``table``'s rows with ``source``'s, as PostgreSQL does it.

    ``table`` and ``source`` are quoted references and ``listed`` the quoted column list.
    Returns ``(mode, statements, undo)``. One statement -- the removal as a data-modifying CTE
    ahead of the copy -- which an autocommit connection runs as a single transaction, so there
    is nothing to undo.
    """
    from rey_lib.db._sqlalchemy import row_replacement_statements  # noqa: PLC0415

    removal, copy = row_replacement_statements(table, source, listed)
    return "each", [f"WITH removed AS ({removal}) {copy}"], []


def constraint_definition(
    conn: Any, schema: str, table: str, name: str, catalog: dict[str, Any],
) -> str:
    """One key's or constraint's standalone definition: added to its table afterwards.

    The clause is the one PostgreSQL itself reports; ``catalog`` is what ``constraint_catalog``
    stated of it and is not needed here. Empty when the server reports none.
    """
    clause = constraint_native_definition(conn, schema, table, name).strip()
    if not clause:
        return ""
    head = (
        f"ALTER TABLE {quote_identifier(schema)}.{quote_identifier(table)} "
        f"ADD CONSTRAINT {quote_identifier(name)}"
    )
    return f"{head} {clause};"


def trigger_native_definition(conn: Any, schema: str, table: str, name: str) -> str:
    """One trigger's CREATE TRIGGER statement as PostgreSQL itself reports it.

    A metadata primitive: ``pg_get_triggerdef``, retrieved by schema, table
    and trigger name -- never by a handle a caller carries, and never
    composed here. Empty when the table has no such trigger.

    ``pg_get_triggerdef`` omits the enabled state, so a state other than the default is
    stated by a following ``ALTER TABLE`` statement.
    """
    rows = fetch_rows(
        conn,
        "SELECT pg_get_triggerdef(tr.oid, true) AS definition, tr.tgenabled AS enabled, "
        "quote_ident(n.nspname) || '.' || quote_ident(c.relname) AS table_name, "
        "quote_ident(tr.tgname) AS trigger_name "
        "FROM pg_trigger tr "
        "JOIN pg_class c ON c.oid = tr.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = :schema AND c.relname = :table AND tr.tgname = :name "
        "AND NOT tr.tgisinternal",
        {"schema": schema, "table": table, "name": name},
    )
    row = rows[0] if rows else {}
    definition = str(row.get("definition") or "")
    state = {"D": "DISABLE", "R": "ENABLE REPLICA", "A": "ENABLE ALWAYS"}.get(
        str(row.get("enabled"))
    )
    if definition and state:
        definition += f";\nALTER TABLE {row['table_name']} {state} TRIGGER {row['trigger_name']}"
    return definition


def constraint_native_definition(conn: Any, schema: str, table: str, name: str) -> str:
    """One constraint's definition as PostgreSQL itself reports it.

    A metadata primitive: ``pg_get_constraintdef`` -- the clause after ADD
    CONSTRAINT <name>, actions and deferrability included -- retrieved by
    schema, table and constraint name, never composed here. Empty when there
    is none.
    """
    rows = fetch_rows(
        conn,
        "SELECT pg_get_constraintdef(con.oid, true) AS definition "
        "FROM pg_constraint con "
        "JOIN pg_class tbl ON tbl.oid = con.conrelid "
        "JOIN pg_namespace n ON n.oid = tbl.relnamespace "
        "WHERE n.nspname = :schema AND tbl.relname = :table AND con.conname = :name",
        {"schema": schema, "table": table, "name": name},
    )
    return str((rows[0] if rows else {}).get("definition") or "")


def index_column_catalog(
    conn: Any, schema: str, table: str, index: str, *, database_name: str = "",
) -> dict[str, Any]:
    """One index on one table as PostgreSQL's catalog states it.

    ``database_name`` is accepted and not used: a PostgreSQL connection reads only its own database
    (backlog 727; SQL Server's reads use it).

    A metadata primitive: what the server says, not DDL. Key columns in key
    order; an expression key has no column name and is left out. Empty when
    the table has no such index.

    Returns:
        ``{"unique", "primary", "columns"}``.
    """
    rows = fetch_rows(
        conn,
        "SELECT x.indisunique AS is_unique, x.indisprimary AS is_primary, a.attname AS column_name "
        "FROM pg_index x "
        "JOIN pg_class idx ON idx.oid = x.indexrelid "
        "JOIN pg_class tbl ON tbl.oid = x.indrelid "
        "JOIN pg_namespace n ON n.oid = tbl.relnamespace "
        "LEFT JOIN LATERAL unnest(x.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord) "
        "ON k.ord <= x.indnkeyatts "
        "LEFT JOIN pg_attribute a ON a.attrelid = tbl.oid AND a.attnum = k.attnum "
        "WHERE n.nspname = :schema AND tbl.relname = :table AND idx.relname = :index "
        "ORDER BY k.ord",
        {"schema": schema, "table": table, "index": index},
    )
    if not rows:
        return {}
    return {
        "unique": bool(rows[0]["is_unique"]),
        "primary": bool(rows[0]["is_primary"]),
        "columns": [str(row["column_name"]) for row in rows if row["column_name"] is not None],
    }


def index_native_definition(conn: Any, schema: str, table: str, index: str) -> str:
    """The CREATE INDEX statement PostgreSQL itself reports for one index.

    A metadata primitive: ``pg_get_indexdef``, retrieved by schema, table and
    index name -- never by a handle a caller carries, and never composed here.
    Empty when there is none.
    """
    rows = fetch_rows(
        conn,
        "SELECT pg_get_indexdef(x.indexrelid) AS definition "
        "FROM pg_index x "
        "JOIN pg_class idx ON idx.oid = x.indexrelid "
        "JOIN pg_class tbl ON tbl.oid = x.indrelid "
        "JOIN pg_namespace n ON n.oid = tbl.relnamespace "
        "WHERE n.nspname = :schema AND tbl.relname = :table AND idx.relname = :index",
        {"schema": schema, "table": table, "index": index},
    )
    return str((rows[0] if rows else {}).get("definition") or "")


def index_definition(
    conn: Any, schema: str, table: str, index: str, catalog: dict[str, Any],
) -> str:
    """One index's definition: the statement PostgreSQL itself reports, ended with a semicolon.

    ``catalog`` is what ``index_column_catalog`` stated of it, and is not needed here: the
    server supplies the whole statement. Empty when it reports none.
    """
    definition = index_native_definition(conn, schema, table, index).rstrip()
    if not definition:
        return ""
    return definition if definition.endswith(";") else definition + ";"


def _validated_page(offset: int, limit: int) -> tuple[int, int]:
    """Return the page bounds, refused rather than clamped when out of range.

    The same rule ``rey_lib.logs.file_hierarchy`` applies to its pages. A
    refusal, not a silent clamp: a caller that asked for a million rows and
    quietly received five hundred has been told something untrue about what it
    is looking at.
    """
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise DatabaseError("offset must be a nonnegative integer.")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise DatabaseError("limit must be a positive integer.")
    if limit > _MAX_PAGE_ROWS:
        raise DatabaseError(f"limit must not exceed {_MAX_PAGE_ROWS}.")
    return offset, limit


def _wrapped(sql_text: str) -> str:
    """Return the reader's query as a subquery this module can build on."""
    inner = str(sql_text or "").strip().rstrip(";").strip()
    if not inner:
        raise DatabaseError("SQL text is required.")
    return f"({inner}) AS {_PAGE_ALIAS}"


def _for_binding(wrapped: str) -> str:
    """Return the wrapped query safe to execute with bound parameters.

    The driver's placeholder is ``%s``, so in a statement that carries
    parameters every literal percent means itself only when doubled. The
    reader's SQL is their own and may well contain one -- ``LIKE '%2024%'`` is
    an ordinary thing to type -- and without this the driver would read it as a
    malformed placeholder and refuse a query that is perfectly valid.

    Only for statements executed *with* parameters. A statement executed
    without them is passed through untouched, because the driver does no
    placeholder scanning there and doubling would leave the percents doubled.
    """
    return wrapped.replace("%", "%%")


def _rendered_filters(
    filters: Optional[list[dict[str, Any]]],
) -> tuple[str, list[Any]]:
    """Return the WHERE clause and the values it binds.

    Only the column name and a chosen operator are written. Every value is
    bound, so nothing a reader typed into a filter box reaches the statement as
    text.

    A filter with a ``path`` (#1143) addresses the value nested at those keys
    inside the column: the keys are bound as one text array, never written,
    and the nested value is compared as its text.
    """
    if not filters:
        return "", []
    clauses: list[str] = []
    values: list[Any] = []
    for one in filters:
        column = str(one.get("column") or "").strip()
        operator = str(one.get("operator") or "equals").strip()
        if not column:
            raise DatabaseError("A filter must name a column.")
        template = _FILTER_OPERATORS.get(operator)
        if template is None:
            raise DatabaseError(
                f"Unknown filter operator '{operator}'. "
                f"Known operators: {sorted(_FILTER_OPERATORS)}."
            )
        path = _filter_path(one)
        if path:
            # The path's placeholder precedes the value's in every template:
            # each one writes its column before its value.
            clauses.append(template.format(
                column=f"({quote_identifier(column)} #>> %s::text[])"))
            values.append(list(path))
            values.append(_nested_value_text(one.get("value")))
        else:
            clauses.append(template.format(column=quote_identifier(column)))
            values.append(one.get("value"))
    return "\nWHERE  " + "\n   AND ".join(clauses), values


def _filter_path(one: dict[str, Any]) -> tuple[str, ...]:
    """The keys a filter's ``path`` names, or none when it names none.

    Raises:
        DatabaseError: When the path is not a list of non-empty keys.
    """
    path = one.get("path")
    if path is None:
        return ()
    if (not isinstance(path, (list, tuple)) or not path
            or not all(isinstance(key, str) and key for key in path)):
        raise DatabaseError("A filter's path must be a list of non-empty keys.")
    return tuple(path)


def _nested_value_text(value: Any) -> Any:
    """A filter value as the text a nested value is compared with.

    A string is compared as itself; any other value as its JSON text, which is
    how a nested number or boolean reads as text. None stays None.
    """
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value)


def _rendered_order(order_by: Optional[list[dict[str, Any]]]) -> str:
    """Return the ORDER BY clause, or nothing when the caller named no order.

    No order is a legitimate answer and is left alone: imposing one would
    silently discard an ORDER BY the reader's own query already carried.
    """
    if not order_by:
        return ""
    terms: list[str] = []
    for one in order_by:
        column = str(one.get("column") or "").strip()
        if not column:
            raise DatabaseError("An ordering must name a column.")
        descending = str(one.get("direction") or "asc").lower() == "desc"
        direction = "DESC" if descending else "ASC"
        terms.append(f"{quote_identifier(column)} {direction}")
    return "\nORDER BY " + ", ".join(terms)


def _refuse_if_not_pageable(core: Any, wrapped: str) -> None:
    """Decline here, before the reader's statement has been executed.

    PostgreSQL decides, not a keyword scan: ``EXPLAIN`` plans the wrapped query
    and runs none of it, so a statement that cannot be a subquery -- a batch, a
    definition, a call, a data-modifying CTE -- fails to parse and is declined
    without having run.

    This ordering is the contract. A declination is answered by executing the
    same statement again on the eager path, so one raised after execution had
    begun would apply an insert or a definition twice.
    """
    from rey_lib.errors.error_utils import UnsupportedDatabaseCapabilityError

    try:
        core.exec_driver_sql(f"EXPLAIN SELECT 1 FROM {wrapped}")
    except Exception as exc:
        original = getattr(exc, "orig", exc)
        state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
        if state == "42501":
            raise DatabaseError(f"Permission denied while reading the query (SQLSTATE 42501). {_reason(exc)}") from None
        if state is not None and state not in {"42601", "0A000"}:
            raise DatabaseError(f"PostgreSQL refused the query (SQLSTATE {state}). {_reason(exc)}") from None
        if state is None:
            raise DatabaseError(f"PostgreSQL could not validate the query. {_reason(exc)}") from None
        raise UnsupportedDatabaseCapabilityError(
            "This statement cannot be paged: it is not a query that can be "
            f"read as a subquery. {_reason(exc)}"
        ) from None


#: The driver's diagnostic fields that name structure, never a value (#1357).
_DIAGNOSTIC_FIELDS: tuple[str, ...] = (
    "schema_name", "table_name", "column_name", "datatype_name", "constraint_name",
)


def _reason(exc: Exception) -> str:
    """One line of a driver failure, for an operator to act on.

    The driver's message and detail can quote the value that failed, so neither
    is kept: the error class, the SQLSTATE and the objects it names are (#1357).
    """
    if isinstance(exc, AppError):
        # Already rey_lib's own governed message, not the driver's.
        return str(exc)
    original = getattr(exc, "orig", exc)
    parts = [type(original).__name__]
    state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    if state:
        parts.append(f"SQLSTATE {state}")
    diag = getattr(original, "diag", None)
    for field in _DIAGNOSTIC_FIELDS:
        named = getattr(diag, field, None) if diag is not None else None
        if named:
            parts.append(f"{field.removesuffix('_name')} {named}")
    return "; ".join(parts)


def execute_page(
    conn: Any,
    sql_text: str,
    *,
    offset: int,
    limit: int,
    order_by: Optional[list[dict[str, Any]]] = None,
    filters: Optional[list[dict[str, Any]]] = None,
    read_only: bool = False,
) -> Any:
    """Return one page of a query, and the exact size of the whole result.

    Both statements run inside one REPEATABLE READ transaction on a connection
    this operation owns, so the count and the rows describe one state. The
    shared handle is used only to reach the Engine: it is AUTOCOMMIT by
    deliberate choice, because every consumer of a configured name holds the
    same object, and opening a transaction on it would suspend all of them.

    Consistency is per response, not per browse. A later page is a new
    transaction and therefore a new snapshot, so a total may change between
    pages as the data does.

    Args:
        conn: Open Rey connection handle, for its Engine.
        sql_text: The query to page, exactly as the reader wrote it.
        offset: Where the page starts.
        limit: The most rows the page may hold.
        order_by: Column/direction mappings, or None to leave the query's own
            ordering alone.
        filters: Column/operator/value mappings, or None.

    Returns:
        One ``PageResult``.

    Raises:
        UnsupportedDatabaseCapabilityError: If this statement cannot be paged.
            Raised before the statement is executed.
        DatabaseError: If the bounds are invalid, or execution failed.
    """
    from rey_lib.db._sqlalchemy import own_connection
    from rey_lib.db.database_query import DatabaseQuery, PageResult

    offset, limit = _validated_page(offset, limit)
    wrapped = _wrapped(sql_text)
    bindable = _for_binding(wrapped)
    where, bound = _rendered_filters(filters)
    order = _rendered_order(order_by)

    with own_connection(conn, isolation_level=_PAGE_ISOLATION) as core:
        # SQLAlchemy otherwise sends an empty parameter container to psycopg,
        # which treats literal LIKE percentages as parameter placeholders.
        # Bound filter calls still carry their actual parameter tuple.
        core = core.execution_options(no_parameters=True)
        with core.begin():
            if read_only:
                core.exec_driver_sql("SET TRANSACTION READ ONLY")
            # Declined here or not at all. Nothing below this line may raise
            # UnsupportedDatabaseCapabilityError.
            _refuse_if_not_pageable(core, wrapped)
            try:
                # DESCRIBED BEFORE IT IS PAGED. A zero-row read gives the column
                # types, so a page holding a document is bounded before any of
                # its rows are fetched rather than trimmed after.
                operation = DatabaseQuery._current()
                if operation is not None:
                    operation._check_cancelled()
                described = core.exec_driver_sql(f"SELECT * FROM {wrapped} LIMIT 0")
                kinds = _column_kinds(described.cursor.description)
                described.close()
                if kinds:
                    limit = min(limit, _DOCUMENT_PAGE_SIZE)

                # Counted with parameters only when a filter supplied one.
                # Which form of the subquery is used follows from that, and
                # from nothing else.
                if operation is not None:
                    operation._check_cancelled()
                if bound:
                    counted = core.exec_driver_sql(
                        f"SELECT count(*) FROM {bindable}{where}",
                        tuple(bound),
                    )
                else:
                    counted = core.exec_driver_sql(
                        f"SELECT count(*) FROM {wrapped}"
                    )
                total = int(counted.scalar() or 0)

                # offset and limit are written in rather than bound. They are
                # integers this module validated, so there is nothing to bind
                # against -- and a page with no filter then carries no
                # parameters at all, which keeps the reader's own percent signs
                # out of the driver's placeholder scan.
                bounds = f"\nOFFSET {offset:d} LIMIT {limit:d}"
                if operation is not None:
                    operation._check_cancelled()
                if bound:
                    paged = core.exec_driver_sql(
                        f"SELECT * FROM {bindable}{where}{order}{bounds}",
                        tuple(bound),
                    )
                else:
                    paged = core.exec_driver_sql(
                        f"SELECT * FROM {wrapped}{order}{bounds}"
                    )
                columns = list(paged.keys())
                rows = [dict(zip(columns, row)) for row in paged.fetchall()]
            except Exception as exc:
                raise DatabaseError(
                    f"The page could not be read: {_reason(exc)}",
                    cancelled=(getattr(exc, "cancelled", False) or
                               getattr(getattr(exc, "orig", exc), "sqlstate", None) == "57014"),
                ) from None

    consumed = offset + len(rows)
    return PageResult(
        columns=columns,
        rows=rows,
        total_row_count=total,
        offset=offset,
        limit=limit,
        next_offset=consumed if consumed < total else None,
        column_kinds=kinds,
        max_page_size=_DOCUMENT_PAGE_SIZE if kinds else None,
    )
