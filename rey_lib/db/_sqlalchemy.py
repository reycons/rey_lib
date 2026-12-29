"""Private SQLAlchemy connection boundary for Rey database providers.

SQLAlchemy objects stay inside :mod:`rey_lib.db`.  Application callers receive
``ReyConnection``, which preserves the small connection surface they already
use while provider implementations use the helpers in this module.
"""

from __future__ import annotations

import threading

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import Any

from rey_lib.errors.error_utils import ConfigError, DatabaseError
from rey_lib.errors.error_utils import UnsupportedDatabaseCapabilityError

#: The bound on physical sessions per logical connection configuration (#1309):
#: one Engine per configuration, at most this many sessions in it, no overflow.
POOL_SIZE = 1
POOL_MAX_OVERFLOW = 0
#: How long a checkout waits for the bound session before it is refused, so that
#: a second checkout ends in an error rather than a hang.
POOL_CHECKOUT_SECONDS = 30.0


def _has_transaction(session: Any) -> bool:
    """Whether ``session`` holds a transaction on the server.

    SQLAlchemy begins a transaction object on every first statement, even on a
    session the driver runs in autocommit, where nothing is held on the server
    and ending the session loses nothing. Only a session the driver is NOT
    running in autocommit holds what it has begun.

    A driver in autocommit still holds what the caller text began on its own
    cursor (an explicit ``BEGIN``), which SQLAlchemy never sees. Such a driver is
    judged by the status it reports: only INTRANS and INERROR (in a transaction,
    or in a failed one) are held. IDLE, UNKNOWN (a bad connection, whose server
    transaction went with it), ACTIVE and no status at all hold nothing.

    Reading the driver connection is never a way to acquire one: a session that
    is closed or invalidated and has no transaction SQLAlchemy tracks holds
    nothing, and is answered without touching ``connection`` (reading it would
    reconnect the one or raise on the other). A tracked transaction is read as
    before, so an invalidated session holding one still surfaces its pending
    rollback.
    """
    probe = getattr(session, "in_transaction", None)
    tracked = callable(probe) and bool(probe())
    if not tracked and (getattr(session, "closed", False)
                        or getattr(session, "invalidated", False)):
        return False
    pooled = getattr(session, "connection", None)
    driver = getattr(pooled, "driver_connection", pooled)
    if getattr(driver, "autocommit", False):
        state = getattr(getattr(driver, "info", None), "transaction_status", None)
        return getattr(state, "name", None) in ("INTRANS", "INERROR")
    return tracked


def _sqlalchemy() -> tuple[Any, Any]:
    try:
        from sqlalchemy import URL, create_engine  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - dependency installation guard
        raise ConfigError(
            "SQLAlchemy is required for PostgreSQL and MySQL connections. "
            "Install it with: pip install 'sqlalchemy>=2,<3'"
        ) from exc
    return URL, create_engine


class ReyConnection:
    """Internal-compatible connection handle returned by ``DBAdapter``.

    This is deliberately not a new application contract.  It implements the
    connection lifecycle methods existing callers use and retains DBAPI cursor
    access solely for approved vendor-specific fallbacks.
    """

    def __init__(self, provider: str, engine: Any, connection: Any = None) -> None:
        """Own the Engine for life; hold a session only while it is in use (#1309).

        ``connection`` is the session the opener verified the configuration
        with, kept as the one in use until ``release_idle``. Every operation on
        this handle uses that one session, so nested use never asks the bounded
        pool for a second.
        """
        self.provider = provider
        self._engine = engine
        self._active: Any = connection
        self._open_cursors = 0
        self._closed = False
        self._guard = threading.RLock()
        self._cancel_guard = threading.Lock()
        self._execution_condition = threading.Condition(self._guard)
        self._execution_thread: int | None = None

    def _wake_execution(self) -> None:
        with self._execution_condition:
            self._execution_condition.notify_all()

    @contextmanager
    def execution(self):
        """Keep one canonical operation on this shared handle until cleanup ends."""
        from rey_lib.db.database_query import DatabaseQuery

        operation = DatabaseQuery._current()
        thread = threading.get_ident()
        if operation is not None:
            operation._bind_wait(self._wake_execution)
        acquired = False
        with self._execution_condition:
            while self._execution_thread not in (None, thread):
                if operation is not None and operation._cancel_event.is_set():
                    break
                self._execution_condition.wait()
            if self._execution_thread is None:
                self._execution_thread = thread
                acquired = True
        try:
            if operation is not None:
                operation._check_cancelled()
            yield
        finally:
            if operation is not None:
                operation._release_native()
            if acquired:
                with self._execution_condition:
                    self._execution_thread = None
                    self._execution_condition.notify_all()

    @contextmanager
    def cancellation_connection(self):
        """MySQL's authorized, bounded, same-identity query-cancellation session."""
        if self.provider != "mysql":
            raise UnsupportedDatabaseCapabilityError("An auxiliary cancellation session is MySQL-only.")
        with self._cancel_guard:
            _, create_engine = _sqlalchemy()
            # Reuse the established Engine's actual connector (including its
            # governed identity/connect hooks); normal pool bounds stay intact.
            engine = create_engine(self._engine.url, creator=self._engine.pool._creator,
                                   pool_size=1, max_overflow=0,
                                   pool_timeout=POOL_CHECKOUT_SECONDS)
            control = ReyConnection(self.provider, engine)
            try:
                yield control
            finally:
                control.close()

    def _session(self) -> Any:
        """The session in use, checked out of the Engine's pool on first need."""
        with self._execution_condition:
            while self._execution_thread not in (None, threading.get_ident()):
                self._execution_condition.wait()
            if self._closed:
                raise DatabaseError("the connection handle is closed")
            if self._active is None:
                self._active = self._engine.connect()
            return self._active

    def _give_back(self) -> Any:
        """Return the session in use to the pool when nothing holds it; else None.

        Nothing is given back while a cursor is open on it or a transaction has
        been begun on it: those are the two ways a caller still holds it.

        The session is closed back to the pool inside the guard (#1394): a checkout
        (``_session``) waits on the guard, never on the pool for a session that is
        being given back.
        """
        with self._guard:
            session = self._active
            if (self._execution_thread not in (None, threading.get_ident())
                    or session is None or self._open_cursors > 0 or _has_transaction(session)):
                return None
            self._active = None
            session.close()
        return session

    def release_idle(self) -> bool:
        """End the idle physical session, if the handle holds one nobody is using.

        Returns True when a session was ended. The Engine stays; the next
        operation checks a fresh session out. Never ends a session a cursor or
        a transaction still holds.

        The give-back and the dispose are one step under the guard (#1394). A
        checkout begun inside that step waited the pool's whole checkout bound
        (30 s) for a session the dispose had already taken; now a checkout either
        completes before the release or begins after it, on the fresh pool.

        This coordinates checkout with release only. A statement executing on the
        session (taken through ``core_connection``, used outside the guard) is not
        tracked as holding it, so releasing while a statement runs is not made safe
        here (#1394 limitation).
        """
        with self._guard:
            if self._closed or self._give_back() is None:
                return False
            self._engine.dispose()
        return True

    def close(self) -> None:
        if self._closed:
            return
        try:
            with self._execution_condition:
                while self._execution_thread not in (None, threading.get_ident()):
                    self._execution_condition.wait()
                session, self._active = self._active, None
            if session is not None:
                session.close()
        finally:
            self._engine.dispose()
            self._closed = True

    def commit(self) -> None:
        self._session().commit()

    def rollback(self) -> None:
        self._session().rollback()

    def cursor(self, *args: Any, **kwargs: Any) -> "ReyCursor":
        """A DBAPI cursor for an approved provider-specific fallback.

        The session stays in use until the cursor is closed.
        """
        with self._guard:
            cursor = raw_dbapi_connection(self).cursor(*args, **kwargs)
            self._open_cursors += 1
        return ReyCursor(self, cursor)

    def _cursor_closed(self) -> None:
        with self._guard:
            self._open_cursors = max(0, self._open_cursors - 1)

    def __enter__(self) -> "ReyConnection":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if exc_type is not None:
            self.rollback()
        self.close()


class ReyCursor:
    """A DBAPI cursor that keeps its handle's session in use until closed (#1309).

    Everything else is the driver cursor's own: execute, fetch, iteration,
    description. Closing it, once, lets the handle give its session back.
    """

    def __init__(self, handle: ReyConnection, cursor: Any) -> None:
        self._handle = handle
        self._cursor = cursor
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._cursor.close()
        finally:
            self._handle._cursor_closed()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._cursor)

    def __enter__(self) -> "ReyCursor":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()


def open_connection(
    provider: str,
    drivername: str,
    *,
    username: str,
    password: str | None,
    host: str,
    port: int,
    database: str,
    connect_args: dict[str, Any] | None = None,
    isolation_level: str = "",
    presenting: Callable[[], AbstractContextManager[None]] | None = None,
) -> ReyConnection:
    """Create an Engine and return its connection behind the Rey handle.

    ``isolation_level`` is applied to the Engine, so it is in force before any
    statement runs and is never toggled per call. PostgreSQL passes AUTOCOMMIT:
    its connections are shared, and an implicit transaction left open by a
    failed statement made every later consumer fail whatever its own SQL said.

    ``presenting`` (#1578), when given, is entered around every physical connect
    the Engine makes -- the first one and each the pool makes later -- so a
    session opened after a credential was refreshed presents the current one.
    """
    URL, create_engine = _sqlalchemy()
    url = URL.create(
        drivername=drivername,
        username=username,
        password=password,
        host=host,
        port=port,
        database=database,
    )
    engine = create_engine(
        url,
        connect_args=connect_args or {},
        # The bound (#1309): one session per configuration, none beyond it, a
        # bounded wait for it, and a stale pooled session noticed before use.
        pool_size=POOL_SIZE,
        max_overflow=POOL_MAX_OVERFLOW,
        pool_timeout=POOL_CHECKOUT_SECONDS,
        pool_pre_ping=True,
        **({"isolation_level": isolation_level} if isolation_level else {}),
    )
    if presenting is not None:
        from sqlalchemy import event  # noqa: PLC0415

        def _connect_presenting(dialect: Any, _record: Any, cargs: Any, cparams: Any) -> Any:
            with presenting():
                return dialect.connect(*cargs, **cparams)

        event.listen(engine, "do_connect", _connect_presenting)
    try:
        connection = engine.connect()
    except Exception:
        engine.dispose()
        raise
    return ReyConnection(provider, engine, connection)


def core_connection(conn: Any) -> Any:
    """Return the private SQLAlchemy Connection for a Rey handle."""
    if not isinstance(conn, ReyConnection):
        raise UnsupportedDatabaseCapabilityError("connection is not SQLAlchemy-backed")
    session = conn._session()
    from rey_lib.db.database_query import DatabaseQuery

    operation = DatabaseQuery._current()
    if operation is not None:
        pooled = session.connection
        operation._bind_native(conn, getattr(pooled, "driver_connection", pooled))
    return session


@contextmanager
def own_connection(conn: Any, *, isolation_level: str = "") -> Iterator[Any]:
    """Check out a connection of this operation's own, from the same Engine.

    For the operation that needs a transaction. The handle a caller holds is
    **shared** -- ``Connection.handle()`` returns one object to every consumer
    of a configured name, and the Console serves requests concurrently -- and
    PostgreSQL handles are opened AUTOCOMMIT precisely so that no consumer can
    leave a transaction open across another's work. Beginning one on the shared
    connection would recreate the failure that decision was made to end.

    So this borrows a second connection from the Engine the handle already
    carries, applies the isolation level to that connection alone, and closes
    it on the way out. The shared connection's state is never read or changed.

    Args:
        conn: A Rey handle, used only to reach its Engine.
        isolation_level: The level to execute under, or "" for the Engine's.

    Yields:
        A SQLAlchemy Connection owned by this operation.

    Raises:
        TypeError: If the handle is not SQLAlchemy-backed.
    """
    if not isinstance(conn, ReyConnection):
        raise UnsupportedDatabaseCapabilityError("connection is not SQLAlchemy-backed")
    # The pool is bounded to one session (#1309): the handle's idle session is
    # given back first so this checkout takes that very session, and a session
    # still held (an open cursor, a begun transaction) makes the wait end in a
    # refusal rather than a hang.
    conn._give_back()
    from sqlalchemy.exc import TimeoutError as PoolTimeout  # noqa: PLC0415

    try:
        borrowed = conn._engine.connect()
    except PoolTimeout as exc:
        from rey_lib.db.database_query import DatabaseQuery

        operation = DatabaseQuery._current()
        if operation is not None:
            operation._check_cancelled()
        raise DatabaseError(
            "no session for the operation: the connection's one session is held "
            f"by an open cursor or transaction (waited {POOL_CHECKOUT_SECONDS:g} s)"
        ) from exc
    try:
        if isolation_level:
            borrowed = borrowed.execution_options(
                isolation_level=isolation_level,
            )
        from rey_lib.db.database_query import DatabaseQuery

        operation = DatabaseQuery._current()
        if operation is not None:
            pooled = borrowed.connection
            operation._bind_native(conn, getattr(pooled, "driver_connection", pooled))
        yield borrowed
    finally:
        # Returned to the pool whatever happened. A borrowed connection left
        # checked out is the leak this whole change is about.
        from rey_lib.db.database_query import DatabaseQuery

        operation = DatabaseQuery._current()
        if operation is not None:
            operation._release_native()
        borrowed.close()


def raw_dbapi_connection(conn: Any) -> Any:
    """Return the driver connection for a narrow vendor-specific fallback."""
    sa_conn = core_connection(conn)
    pool_connection = sa_conn.connection
    return getattr(pool_connection, "driver_connection", pool_connection)


def is_sqlalchemy_connection(conn: Any) -> bool:
    return isinstance(conn, ReyConnection)


def _reading(conn: Any) -> Any:
    """Hold ``conn`` for one read that uses its session beyond taking it (#3235).

    An Inspector keeps the session across many statements with no cursor or
    transaction to show for it; unheld, another thread's operation on the shared
    handle gives that session back under it. A handle that is not SQLAlchemy-backed
    holds nothing here and is refused by ``core_connection``.
    """
    return conn.execution() if isinstance(conn, ReyConnection) else nullcontext()


def inspect_schema(conn: Any, schema: str) -> dict[str, Any]:
    """Return normalized Inspector metadata without exposing SA objects."""
    try:
        from sqlalchemy import inspect  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - dependency installation guard
        raise ConfigError("SQLAlchemy is required for database inspection.") from exc

    with _reading(conn):
        sa_conn = core_connection(conn)
        inspector = inspect(sa_conn)
        tables: list[dict[str, Any]] = []
        for table_name in inspector.get_table_names(schema=schema):
            columns = []
            for column in inspector.get_columns(table_name, schema=schema):
                column_type = column.get("type")
                if hasattr(column_type, "compile"):
                    type_name = str(column_type.compile(dialect=sa_conn.dialect))
                else:
                    type_name = str(column_type or "")
                columns.append(
                    {
                        "name": str(column.get("name", "")),
                        "type": type_name,
                        "nullable": bool(column.get("nullable", True)),
                        "default": column.get("default"),
                    }
                )
            tables.append(
                {
                    "name": str(table_name),
                    "columns": columns,
                    "primary_key": dict(
                        inspector.get_pk_constraint(table_name, schema=schema) or {}
                    ),
                    "foreign_keys": [
                        dict(value)
                        for value in inspector.get_foreign_keys(table_name, schema=schema)
                    ],
                    "indexes": [
                        dict(value)
                        for value in inspector.get_indexes(table_name, schema=schema)
                    ],
                    "unique_constraints": [
                        dict(value)
                        for value in inspector.get_unique_constraints(table_name, schema=schema)
                    ],
                    "check_constraints": [
                        dict(value)
                        for value in inspector.get_check_constraints(table_name, schema=schema)
                    ],
                }
            )

        views = [
            {
                "name": str(view_name),
                "definition": inspector.get_view_definition(view_name, schema=schema),
            }
            for view_name in inspector.get_view_names(schema=schema)
        ]
        return {
            "schemas": [str(name) for name in inspector.get_schema_names()],
            "tables": tables,
            "views": views,
        }


def inspect_schema_structure(conn: Any, schema: str) -> dict[str, Any]:
    """The schema's structure facts in the shape every provider answers (backlog 725).

    The provider-side implementation of ``schema_metadata`` for the providers
    SQLAlchemy inspects. Tables by name with their keys, indexes and
    constraints; views by name. No column facts (those are table_column_catalog's,
    724) and no view definitions (DatabaseView.read_ddl's) -- and nothing here
    constructs a database object.
    """
    try:
        from sqlalchemy import inspect  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - dependency installation guard
        raise ConfigError("SQLAlchemy is required for database inspection.") from exc

    with _reading(conn):
        inspector = inspect(core_connection(conn))
        tables: list[dict[str, Any]] = []
        for table_name in inspector.get_table_names(schema=schema):
            pk = inspector.get_pk_constraint(table_name, schema=schema) or {}
            tables.append({
                "name": str(table_name),
                "primary_key": (
                    {"name": pk.get("name"),
                     "constrained_columns": list(pk.get("constrained_columns") or [])}
                    if pk.get("constrained_columns") else {}
                ),
                "foreign_keys": [
                    {"name": fk.get("name"),
                     "constrained_columns": list(fk.get("constrained_columns") or []),
                     "referred_schema": fk.get("referred_schema"),
                     "referred_table": fk.get("referred_table"),
                     "referred_columns": list(fk.get("referred_columns") or [])}
                    for fk in inspector.get_foreign_keys(table_name, schema=schema)
                ],
                "indexes": [
                    {"name": ix.get("name"),
                     "column_names": list(ix.get("column_names") or []),
                     "unique": bool(ix.get("unique", False))}
                    for ix in inspector.get_indexes(table_name, schema=schema)
                ],
                "unique_constraints": [
                    {"name": uq.get("name"), "column_names": list(uq.get("column_names") or [])}
                    for uq in inspector.get_unique_constraints(table_name, schema=schema)
                ],
                "check_constraints": [
                    {"name": ck.get("name")}
                    for ck in inspector.get_check_constraints(table_name, schema=schema)
                ],
            })
        views = [{"name": str(name)} for name in inspector.get_view_names(schema=schema)]
        return {"tables": tables, "views": views}


def inspect_primary_key(conn: Any, schema: str, table: str) -> list[str]:
    """One table's primary-key columns, in key order, as the inspector reports them.

    The same read ``inspect_schema_structure`` makes for every table, scoped to
    one table, for the providers SQLAlchemy inspects. Empty when the table has
    no primary key.
    """
    with _reading(conn):
        inspector, _ = _inspector(conn)
        constraint = inspector.get_pk_constraint(table, schema=schema) or {}
    return [str(name) for name in constraint.get("constrained_columns") or []]


def row_replacement_statements(table: str, source: str, listed: str) -> tuple[str, str]:
    """The two statements that replace a table's rows: its removal and the copy of a source.

    ``table``, ``source`` and ``listed`` (the column list) are already written as the
    provider quotes them, so they are emitted verbatim. Returns ``(removal, copy)``.
    """
    from sqlalchemy import column, delete, insert, select
    from sqlalchemy import table as table_construct
    from sqlalchemy.sql import quoted_name

    columns = quoted_name(listed, False)
    target = table_construct(quoted_name(table, False), column(columns))
    origin = table_construct(quoted_name(source, False))
    removal = str(delete(target).compile())
    chosen = select(column(columns)).select_from(origin)
    copy = str(insert(target).from_select([columns], chosen).compile())
    return removal, copy.replace(" \nFROM ", " FROM ")


def table_statement_head(qualified: str) -> str:
    """The opening of a table's creation statement, up to its column list (#3040).

    Written by SQLAlchemy's own table-creation construct, as the providers' row statements
    are, so a provider module holds the statement as a construct and not as text. The name
    is the provider's own, already quoted and qualified, and is emitted as given.
    """
    from sqlalchemy import MetaData, Table  # noqa: PLC0415
    from sqlalchemy.schema import CreateTable  # noqa: PLC0415
    from sqlalchemy.sql import quoted_name  # noqa: PLC0415

    construct = CreateTable(Table(quoted_name(qualified, False), MetaData()))
    return str(construct.compile()).strip().rsplit(" (", 1)[0]


def delete_statement(table: str) -> str:
    """The statement that removes every row of a table, written by SQLAlchemy's own construct.

    ``table`` is the provider's own reference, already quoted and qualified, emitted as given.
    """
    from sqlalchemy import delete  # noqa: PLC0415
    from sqlalchemy import table as table_construct  # noqa: PLC0415
    from sqlalchemy.sql import quoted_name  # noqa: PLC0415

    return str(delete(table_construct(quoted_name(table, False))).compile())


def _inspector(conn: Any) -> tuple[Any, Any]:
    try:
        from sqlalchemy import inspect  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - dependency installation guard
        raise ConfigError("SQLAlchemy is required for database inspection.") from exc
    sa_conn = core_connection(conn)
    return inspect(sa_conn), sa_conn


def _primitive(value: Any) -> str | int | float | bool | None:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def metadata_list_schemas(conn: Any, catalog: str) -> list[dict[str, Any]]:
    with _reading(conn):
        inspector, _sa_conn = _inspector(conn)
        return [
            {"catalog": str(catalog), "name": str(name)}
            for name in inspector.get_schema_names()
        ]


def metadata_get_columns(
    conn: Any,
    catalog: str,
    schema: str,
    table: str,
) -> list[dict[str, Any]]:
    with _reading(conn):
        inspector, sa_conn = _inspector(conn)
        result: list[dict[str, Any]] = []
        for position, column in enumerate(
            inspector.get_columns(table, schema=schema), start=1
        ):
            column_type = column.get("type")
            type_text = (
                str(column_type.compile(dialect=sa_conn.dialect))
                if hasattr(column_type, "compile")
                else str(column_type or "")
            )
            result.append(
                {
                    "catalog": str(catalog),
                    "schema": str(schema),
                    "table": str(table),
                    "name": str(column.get("name", "")),
                    "ordinal_position": position,
                    "type": type_text,
                    "nullable": bool(column.get("nullable", True)),
                    "default": _primitive(column.get("default")),
                }
            )
    return result

