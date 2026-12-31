"""Private SQLAlchemy connection boundary for Rey database providers.

SQLAlchemy objects stay inside :mod:`rey_lib.db`.  Application callers receive
``ReyConnection``, which preserves the small connection surface they already
use while provider implementations use the helpers in this module.
"""

from __future__ import annotations

import random
import threading
import time
import weakref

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
#: PostgreSQL sessions beyond the first, for operations running at once (#3217):
#: six for one configured connection, and nothing opened in advance.
POOL_OPERATION_OVERFLOW = 5
#: How long an operation waits for the session in hand before adding one.
EXTRA_SESSION_WAIT_SECONDS = 0.05
#: Server places kept for every process's first sessions; an added session is
#: admitted only outside them (#3217, plan section 3.2: 36 in ordinary use).
FIRST_SESSION_RESERVE = 36
# A wait for a session longer than this leaves one log record (#3217 O3).
RECORDED_WAIT_SECONDS = 0.25
# Where a physical session records when the credential it was opened with expires (#3298).
_UNTIL = "rey_credential_expires_at"
# Marks a physical session already admitted, so reusing it is not judged again (#3217).
_ADMITTED = "rey_admitted"
# What a PostgreSQL session forgets as it goes back to the pool: cursors, role and
# settings, listens, advisory locks, plans, temporary tables and sequence state. Not
# DISCARD ALL, which would also drop the driver's own prepared statements.
_FORGET = ("CLOSE ALL", "SET SESSION AUTHORIZATION DEFAULT", "RESET ALL", "UNLISTEN *",
           "SELECT pg_advisory_unlock_all()", "DISCARD PLANS", "DISCARD TEMP",
           "DISCARD SEQUENCES")


def _admits_nothing_once_expired(
    session_for: Callable[[Any], Any],
) -> Callable[[Any], Any]:
    """Refuse further work on an expired session that an open cursor still holds (#3298).

    The cursor's own work finishes.  An operation already executing, and a transaction
    already open, are admitted work and are not refused.
    """

    def admit(handle: Any) -> Any:
        """The session, unless this call would add work to an expired one."""
        session = session_for(handle)
        if (session is handle._active and handle._open_cursors
                and not getattr(handle._local, "ending", False)
                and handle._execution_thread is None and _expired(session)
                and not getattr(handle._local, "scoped", False)
                and not _has_transaction(session)):
            raise DatabaseError(
                "the session's credential has expired; it admits no further work "
                "until the cursor open on it is closed")
        return session

    return admit


def _retires_once_idle(closed: Callable[[Any], None]) -> Callable[[Any], None]:
    """End an expired session as soon as the last work holding it completes (#3298)."""

    def retire(handle: Any) -> None:
        """Run the completion, then retire the session nothing else holds.

        ``commit`` and ``rollback`` finish admitted work, so the session is theirs
        even once its credential has expired.
        """
        ending = getattr(handle._local, "ending", False)
        handle._local.ending = True
        try:
            closed(handle)
        finally:
            handle._local.ending = ending
        with handle._guard:
            if not handle._open_cursors and handle._execution_thread is None:
                handle._retire_expired()

    return retire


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

    ONE SESSION FOR EACH OPERATION RUNNING AT ONCE (#3217), PostgreSQL. A slow
    operation no longer holds up another on the same configured connection:
    while the handle's own session is in use, the next operation takes one of
    up to five more, which is ended when it is done. A transaction an operation
    leaves open stays with that ``DatabaseQuery`` alone. Other providers keep
    one session and admit one thread at a time.
    """

    def __init__(self, provider: str, engine: Any, connection: Any = None) -> None:
        """Own the Engine for life; hold a session only while it is in use (#1309).

        ``connection`` is the session the opener verified the configuration
        with, kept as the handle's own until ``release_idle``.
        """
        self.provider = provider
        self._engine = engine
        self._active = connection
        self._open_cursors = 0
        self._closed = False
        self._guard = threading.RLock()
        self._cancel_guard = threading.Lock()
        self._execution_condition = threading.Condition(self._guard)
        self._execution_thread: int | None = None
        self._concurrent = provider == "postgres"
        self._local = threading.local()
        self._base_owner: int | None = None   # thread whose operation has the own session
        self._running = 0                     # operations under way
        self._extras = 0                      # sessions beyond the handle's own
        self._held: dict[int, Any] = {}       # id(operation) -> session in a transaction
        self._queue: list[object] = []        # operations waiting, in order of arrival
        self._checking = False                # one extra is admitted at a time
        self._closing = False                 # no new operation once close began

    def _wake_execution(self) -> None:
        with self._execution_condition:
            self._execution_condition.notify_all()

    @contextmanager
    def execution(self, paged: bool = False) -> Iterator[None]:
        """Give one canonical operation its session until cleanup ends.

        A ``paged`` read waits for a session no longer than it waited for one
        before (#3217 O2); a statement waits as long as it has to.
        """
        from rey_lib.db.database_query import DatabaseQuery  # noqa: PLC0415

        operation = DatabaseQuery._current()
        if not self._concurrent:
            with self._serialized(operation):
                yield
            return
        if getattr(self._local, "scoped", False):
            # Nested work of the same call chain uses the session it already has.
            try:
                if operation is not None:
                    operation._check_cancelled()
                yield
            finally:
                if operation is not None:
                    operation._release_native()
            return
        if operation is not None:
            operation._bind_wait(self._wake_execution)
        taken = False
        session = None
        try:
            session = self._take(operation, POOL_CHECKOUT_SECONDS if paged else None)
            taken = True
            self._local.scoped, self._local.session = True, session
            if operation is not None:
                operation._check_cancelled()
            yield
        finally:
            self._local.scoped, self._local.session = False, None
            try:
                if operation is not None:
                    operation._release_native()
            finally:
                if taken:
                    self._finish(operation, session)

    @contextmanager
    def _serialized(self, operation: Any) -> Iterator[None]:
        """Admit one thread at a time to a provider's one session."""
        thread = threading.get_ident()
        if operation is not None:
            operation._bind_wait(self._wake_execution)
        acquired = False
        try:
            with self._execution_condition:
                while (self._execution_thread not in (None, thread)
                       and not (operation is not None and operation._cancel_event.is_set())):
                    self._execution_condition.wait()
                if self._execution_thread is None:
                    self._retire_expired()
                    self._execution_thread = thread
                    acquired = True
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

    def _take(self, operation: Any, longest: float | None = None) -> Any:
        """The session for one operation: None for the handle's own, else another.

        The one its open transaction is on, where it has one. Otherwise, in
        order of arrival: the handle's own when free, and after a moment's wait
        for it one more, so that one operation at a time never opens a second.
        """
        ticket = object()
        arrived = time.monotonic()
        limit = ""                            # the capacity limit this wait reached
        deadline = None if longest is None else arrived + longest
        with self._execution_condition:
            if operation is not None and id(operation) in self._held:
                operation._check_cancelled()
                self._running += 1
                return self._held.pop(id(operation))
            if self._closing:
                raise DatabaseError("the connection handle is closed")
            self._queue.append(ticket)
        try:
            while True:
                with self._execution_condition:
                    if operation is not None:
                        operation._check_cancelled()
                    if self._closed:
                        raise DatabaseError("the connection handle is closed")
                    if self._queue[0] is not ticket:
                        if self._extras >= POOL_OPERATION_OVERFLOW:
                            limit = limit or "N1"
                        self._await_session(deadline)
                        continue
                    if (self._base_owner is None and not self._own_session_held()
                            and self._extras <= POOL_OPERATION_OVERFLOW):
                        self._retire_expired()
                        self._base_owner = threading.get_ident()
                        self._running += 1
                        return None
                    remaining = arrived + EXTRA_SESSION_WAIT_SECONDS - time.monotonic()
                    # The moment's wait spares a login; with a session already
                    # logged in and idle there is none to spare.
                    if remaining > 0 and not self._idle_sessions():
                        self._execution_condition.wait(remaining)
                        continue
                    if self._extras >= POOL_OPERATION_OVERFLOW or self._checking:
                        if self._extras >= POOL_OPERATION_OVERFLOW:
                            limit = limit or "N1"
                        self._await_session(deadline)
                        continue
                    self._extras += 1
                    self._running += 1
                    self._checking = True
                try:
                    session = self._extra_session()
                finally:
                    with self._execution_condition:
                        self._checking = False
                        self._execution_condition.notify_all()
                if session is not None:
                    return session
                limit = "N2"
                with self._execution_condition:
                    # Refused: wait for room here or on the server, then try again.
                    self._await_session(deadline, random.uniform(0.5, 1.5))
        finally:
            with self._execution_condition:
                self._queue.remove(ticket)
                self._execution_condition.notify_all()
            waited = time.monotonic() - arrived
            if limit and waited > RECORDED_WAIT_SECONDS:
                from rey_lib.logs import AppLogger  # noqa: PLC0415

                AppLogger(__name__).warning(
                    f"connection: an operation waited {waited:.3f} s for a session; "
                    f"limit reached: {limit}")

    def _idle_sessions(self) -> int:
        """How many logged-in sessions the pool is keeping for reuse."""
        pool = getattr(self._engine, "pool", None)
        return pool.checkedin() if pool is not None else 0

    def _await_session(self, deadline: float | None, pause: float | None = None) -> None:
        """Wait to be woken, refusing an operation whose time limit has passed."""
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise DatabaseError(
                    "no session became free for this paged read within its time limit")
            pause = left if pause is None else min(pause, left)
        self._execution_condition.wait(pause)

    def _own_session_held(self) -> bool:
        """Whether the handle's own session is held by a cursor or a transaction."""
        return self._active is not None and (
            self._open_cursors > 0 or _has_transaction(self._active))

    def _extra_session(self) -> Any:
        """Open and admit one more session; None where the server has no room."""
        from sqlalchemy.exc import OperationalError  # noqa: PLC0415

        session = None
        admitted = False
        try:
            session = self._engine.connect()
            kept = _pool_record(session)
            # Only a new physical session takes a place on the server.
            admitted = bool(kept and kept.get(_ADMITTED)) or self._admitted(session)
            if admitted and kept is not None:
                kept[_ADMITTED] = True
        except OperationalError as exc:
            if not _server_is_full(exc):
                raise
        finally:
            if not admitted:
                if session is not None:
                    _end_physically(session)
                with self._execution_condition:
                    self._extras -= 1
                    self._running -= 1
                    self._execution_condition.notify_all()
        return session if admitted else None

    def _admitted(self, session):
        """Whether this new session is admitted, leaving it with no transaction open.

        The count is a statement, so SQLAlchemy begins a transaction for it. Left open,
        the session refuses the isolation change a paged read makes (#3217).
        """
        try:
            return self._within_threshold(session)
        finally:
            session.rollback()

    def _within_threshold(self, session: Any) -> bool:
        """Whether the server still has its reserve with this session counted (#3217 B1)."""
        dialect = getattr(getattr(self._engine, "dialect", None), "name", "")
        if dialect != "postgresql":
            return True
        from sqlalchemy import Integer, cast, column, func, select, table  # noqa: PLC0415

        def setting(name: str) -> Any:
            """One server setting as a number; 0 where the server has none."""
            return cast(func.coalesce(func.current_setting(name, True), "0"), Integer)

        activity = table("pg_stat_activity", column("usename"), column("datid"))
        counted = select(func.count()).select_from(activity).where(
            activity.c.usename.is_not(None), activity.c.datid.is_not(None))
        limit, sessions = session.execute(select(
            setting("max_connections") - setting("superuser_reserved_connections")
            - setting("reserved_connections"), counted.scalar_subquery())).one()
        return int(sessions) <= int(limit) - FIRST_SESSION_RESERVE

    def _finish(self, operation: Any, session: Any) -> None:
        """Take an operation's session back, or keep it for its open transaction."""
        extra = session is not None
        kept = session if extra else self._active
        retain = operation is not None and kept is not None and _has_transaction(kept)
        surplus = None
        with self._execution_condition:
            self._running -= 1
            if not extra:
                self._base_owner = None
                if retain:
                    # It is its owner's alone now; the handle takes another.
                    self._active = None
                    self._extras += 1
            if retain:
                self._held[id(operation)] = kept
                weakref.finalize(operation, self._owner_ended, id(operation))
            elif not extra:
                self._retire_expired()
                if (self._extras and not self._queue and self._active is not None
                        and not self._own_session_held()):
                    # Idle beside sessions in use, with nothing waiting for it. It
                    # counts as one of them until it has closed.
                    surplus, self._active = self._active, None
                    self._extras += 1
            self._execution_condition.notify_all()
        if extra and not retain:
            # A cancel request may still be on its way to a cancelled operation's
            # session, so that one is not given to another.
            cancel = getattr(operation, "_cancel_event", None)
            cancelled = cancel is not None and cancel.is_set()
            self._end_counted(session, reuse=not cancelled)
        if surplus is not None:
            self._end_counted(surplus, reuse=True)

    def _end_counted(self, session: Any, reuse: bool = False) -> None:
        """Give up one counted session; its place is free only once that is done (#3217).

        ``reuse`` returns it to the pool, still authenticated, for the next
        operation. One that holds a transaction, has expired or cannot be read
        is ended instead.
        """
        try:
            if (reuse and _resets(session) and not self._closing and not _has_transaction(session)
                    and not _expired(session)):
                session.close()
            else:
                _end_physically(session)
        finally:
            with self._execution_condition:
                self._extras -= 1
                self._execution_condition.notify_all()

    def renew_with(self, expiry: Callable[[], float | None],
                   opened_until: float | None) -> None:
        """Retire each session once the credential it was opened with expires (#3298).

        ``expiry`` answers when the credential current now expires, and refuses
        where no session may be opened; it is asked before every physical
        connect. ``opened_until`` is that moment for the session already held.
        A retired session is replaced inside this handle, so the ceiling is one.
        """
        from sqlalchemy import event, exc  # noqa: PLC0415

        def record_expiry(_dialect: Any, record: Any, _cargs: Any, _cparams: Any) -> None:
            until = expiry()
            if _past(until):
                raise DatabaseError("connection: the signed-in user's credential has expired")
            record.info[_UNTIL] = until

        def refuse_expired(_driver: Any, record: Any, _proxy: Any) -> None:
            if _past(record.info.get(_UNTIL)):
                # The pool closes this one and connects again with the current credential.
                raise exc.DisconnectionError("the session's credential has expired")

        event.listen(self._engine, "do_connect", record_expiry, insert=True)
        event.listen(self._engine, "checkout", refuse_expired)
        with self._guard:
            if self._active is not None:
                self._active.connection.info[_UNTIL] = opened_until

    def _retire_expired(self) -> None:
        """End the handle's own expired session, once nothing holds it. Guard held."""
        session = self._active
        if (session is None or not _expired(session) or self._own_session_held()
                or self._base_owner is not None):
            return
        self._active = None
        _end_physically(session)

    def _owner_ended(self, key: int) -> None:
        """A transaction's owner is gone. This runs on any thread: only start the work."""
        threading.Thread(target=self._abandon, args=(key,), daemon=True).start()

    def _abandon(self, key: int) -> None:
        """Roll back and end the session of a transaction whose owner has ended."""
        from rey_lib.logs import AppLogger  # noqa: PLC0415

        with self._execution_condition:
            session = self._held.pop(key, None)
        if session is None:
            return
        try:
            session.rollback()
        finally:
            _end_physically(session)
            with self._execution_condition:
                self._extras -= 1
                self._execution_condition.notify_all()
            AppLogger(__name__).warning(
                "connection: rolled back a transaction whose owner ended")

    @contextmanager
    def cancellation_connection(self) -> Iterator["ReyConnection"]:
        """MySQL's authorized, bounded, same-identity query-cancellation session."""
        if self.provider != "mysql":
            raise UnsupportedDatabaseCapabilityError(
                "An auxiliary cancellation session is MySQL-only.")
        with self._cancel_guard:
            from sqlalchemy import create_engine  # noqa: PLC0415

            # Reuse the established Engine's actual connector (including its
            # governed identity/connect hooks); normal pool bounds stay intact.
            engine = create_engine(
                self._engine.url, creator=self._engine.pool._creator,
                pool_size=1, max_overflow=0, pool_timeout=POOL_CHECKOUT_SECONDS)
            control = ReyConnection(self.provider, engine)
            try:
                yield control
            finally:
                control.close()

    @_admits_nothing_once_expired
    def _session(self) -> Any:
        """The session this call chain works on, checked out on first need."""
        session = getattr(self._local, "session", None)
        if session is not None:
            return session
        with self._execution_condition:
            me = threading.get_ident()
            # Use outside an operation waits for whoever has the handle's own session.
            arrived = time.monotonic()
            while (self._execution_thread not in (None, me)
                   or self._base_owner not in (None, me)):
                self._execution_condition.wait()
            waited = time.monotonic() - arrived
            if self._concurrent and waited > RECORDED_WAIT_SECONDS:
                self._record_unscoped_wait(waited)
            if self._closed:
                raise DatabaseError("the connection handle is closed")
            # An operation already on the session keeps it until it is done.
            if (self._execution_thread is None
                    and not getattr(self._local, "scoped", False)):
                self._retire_expired()
            if self._active is None:
                self._active = self._first_session()
            return self._active

    def _record_unscoped_wait(self, waited: float) -> None:
        """Record a wait by a call made outside any operation, naming its caller (#3217 O3)."""
        import traceback  # noqa: PLC0415

        from rey_lib.logs import AppLogger  # noqa: PLC0415

        callers = " < ".join(
            f"{frame.name}:{frame.lineno}"
            for frame in reversed(traceback.extract_stack(limit=8)[:-2]))
        AppLogger(__name__).warning(
            f"connection: a call outside an operation waited {waited:.3f} s for the "
            f"connection's own session; caller: {callers}")

    def _first_session(self) -> Any:
        """Open the handle's own session, trying again while the server is full (#3217 B3)."""
        from rey_lib.db.database_query import DatabaseQuery  # noqa: PLC0415
        from sqlalchemy.exc import OperationalError  # noqa: PLC0415

        operation = DatabaseQuery._current()
        deadline = time.monotonic() + POOL_CHECKOUT_SECONDS
        while True:
            try:
                return self._engine.connect()
            except OperationalError as exc:
                if (not self._concurrent or not _server_is_full(exc)
                        or time.monotonic() >= deadline):
                    raise
            self._execution_condition.wait(random.uniform(0.5, 1.5))
            if operation is not None:
                operation._check_cancelled()
            if self._closed:
                raise DatabaseError("the connection handle is closed")

    def _borrow(self) -> Any:
        """A session for a read that needs one to itself (#3217 R10).

        An operation already on an extra session reads on that one: taking a
        second beside it would pass the ceiling.
        """
        session = getattr(self._local, "session", None)
        if session is None:
            return self._engine.connect()
        if _has_transaction(session):
            # A paged read declines, so the run takes the transaction's own session.
            from rey_lib.errors.error_utils import UnsupportedDatabaseCapabilityError

            raise UnsupportedDatabaseCapabilityError(
                "this query has a transaction open: commit or roll it back first")
        # An earlier statement leaves SQLAlchemy a transaction of its own even in
        # autocommit, where the server holds none; the read cannot be set up over it.
        if getattr(session, "in_transaction", bool)():
            session.rollback()
        return _Lent(session)

    def _give_back(self) -> Any:
        """Give the handle's own session back when nothing holds it, answering it; else None.

        Nothing is given back while another thread's operation is on it, a cursor
        is open on it or a transaction has been begun on it: those are the ways a
        caller still holds it. An operation with a transaction of its own open
        may not take a second session beside it.

        The session is closed back to the pool inside the guard (#1394): a checkout
        (``_session``) waits on the guard, never on the pool for a session that is
        being given back.
        """
        from rey_lib.db.database_query import DatabaseQuery  # noqa: PLC0415

        with self._guard:
            operation = DatabaseQuery._current()
            if operation is not None and id(operation) in self._held:
                raise DatabaseError(
                    "this query has a transaction open: commit or roll it back first")
            session = self._active
            if session is None:
                return None
            me = threading.get_ident()
            if (self._execution_thread not in (None, me)
                    or self._base_owner not in (None, me)
                    or self._open_cursors or _has_transaction(session)):
                return None
            self._active = None
            session.close()
            return session

    def release_idle(self) -> bool:
        """End the idle physical session, if the handle holds one nobody is using.

        Returns True when a session was ended. The Engine stays; the next
        operation checks a fresh session out. Never ends a session a cursor, a
        transaction or an operation still holds, and never empties the pool while
        another session of this handle is in use (#3217).

        The give-back and the dispose are one step under the guard (#1394).
        """
        with self._guard:
            if self._closed:
                return False
            given = self._give_back() is not None
            pool = getattr(self._engine, "pool", None)
            if (self._extras or self._base_owner is not None or self._active is not None
                    or (pool is not None and pool.checkedout())):
                return given
            # Wholly idle: end what the pool keeps for reuse too.
            if not given and not (pool is not None and pool.checkedin()):
                return False
            self._engine.dispose()
            return True

    def close(self) -> None:
        """Wait for running operations, end every session and dispose the Engine."""
        own = 1 if getattr(self._local, "scoped", False) else 0
        with self._execution_condition:
            if self._closed:
                return
            self._closing = True
            while (self._execution_thread not in (None, threading.get_ident())
                   or self._running > own):
                self._execution_condition.wait()
            session, self._active = self._active, None
            held, self._held = list(self._held.values()), {}
            self._closed = True
            self._execution_condition.notify_all()
        for one in held:
            _end_physically(one)
        if session is not None:
            session.close()
        self._engine.dispose()

    @_retires_once_idle
    def commit(self) -> None:
        self._session().commit()

    @_retires_once_idle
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

    @_retires_once_idle
    def _cursor_closed(self) -> None:
        with self._guard:
            self._open_cursors = max(0, self._open_cursors - 1)

    def __enter__(self) -> "ReyConnection":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if exc_type is not None:
            self.rollback()
        self.close()


class _Lent:
    """An operation's own session lent to a read, and given back as it was (#3217)."""

    def __init__(self, session: Any) -> None:
        """Keep how the session was set when it was lent."""
        self._lent = session
        pooled = getattr(session, "connection", None)
        driver = getattr(pooled, "driver_connection", pooled)
        self._autocommit = bool(getattr(driver, "autocommit", False))
        self._options = dict(getattr(session, "get_execution_options", dict)())

    def __getattr__(self, name: str) -> Any:
        return getattr(self._lent, name)

    def close(self) -> None:
        """The operation ends the session, not the read; the read's settings end here."""
        session = self._lent
        if getattr(session, "closed", False) or getattr(session, "invalidated", False):
            return
        current = dict(getattr(session, "get_execution_options", dict)())
        # Refused at lending while a transaction was open, so this one is the read's.
        if getattr(session, "in_transaction", bool)():
            session.rollback()
        restored: dict[str, Any] = {}
        if current.get("isolation_level") != self._options.get("isolation_level"):
            restored["isolation_level"] = self._options.get("isolation_level") or (
                "AUTOCOMMIT" if self._autocommit else session.default_isolation_level)
        for name in ("no_parameters", "postgresql_readonly"):
            if current.get(name) != self._options.get(name):
                restored[name] = self._options.get(name, False)
        if restored:
            session.execution_options(**restored)


def _overflow(provider: str) -> int:
    """How many sessions beyond one an Engine of ``provider`` may hold (#3217)."""
    return POOL_OPERATION_OVERFLOW if provider == "postgres" else POOL_MAX_OVERFLOW


def _past(until: float | None) -> bool:
    """Whether a credential's expiry has been reached; None never expires."""
    return until is not None and time.time() >= until


def _expired(session: Any) -> bool:
    """Whether ``session`` was opened with a credential that has since expired (#3298)."""
    if getattr(session, "closed", False) or getattr(session, "invalidated", False):
        return False
    info = getattr(getattr(session, "connection", None), "info", None)
    return isinstance(info, dict) and _past(info.get(_UNTIL))


def _resets(session: Any) -> bool:
    """Whether the session's pool clears its state when it takes it back.

    Only such a session may be kept for another operation: any other would hand
    that operation this one's temporary tables and settings (#3217).
    """
    pool = getattr(getattr(session, "engine", None), "pool", None)
    # Read from the listener list: event.contains() loses a pool once disposed.
    return pool is not None and _forget_session_state in list(pool.dispatch.reset)


def _forget_session_state(driver: Any, _record: Any, _state: Any) -> None:
    """Leave a PostgreSQL session going idle in the pool with nothing of its last use."""
    if getattr(driver, "closed", False):
        return
    driver.rollback()
    autocommit = driver.autocommit
    driver.autocommit = True
    try:
        # One at a time: sent as one batch they slowed the session's later reads.
        for command in _FORGET:
            driver.execute(command, prepare=False)
    finally:
        driver.autocommit = autocommit


def _pool_record(session: Any) -> dict[str, Any] | None:
    """What the pool keeps with a session's physical connection; None where it has none."""
    info = getattr(getattr(session, "connection", None), "info", None)
    return info if isinstance(info, dict) else None


def _end_physically(session: Any) -> None:
    """End a session at the server before its place in the pool is free (#3217).

    Invalidating closes the driver connection while the pool still counts it;
    detaching first would admit another while this one was still open.
    """
    invalidate = getattr(session, "invalidate", None)
    if invalidate is not None and not getattr(session, "closed", False):
        invalidate()
    session.close()


def _server_is_full(exc: Exception) -> bool:
    """Whether a connect was refused only because the server has no room."""
    said = str(exc)
    return "too many clients" in said or "remaining connection slots" in said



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
        # PostgreSQL keeps every place it has for reuse (#3217): an overflow place
        # would be closed on return and logged in again for the next operation.
        pool_size=POOL_SIZE + _overflow(provider),
        max_overflow=POOL_MAX_OVERFLOW,
        pool_use_lifo=True,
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
    if provider == "postgres":
        from sqlalchemy import event  # noqa: PLC0415

        if getattr(engine, "pool", None) is not None:
            event.listen(engine.pool, "reset", _forget_session_state)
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
        borrowed = conn._borrow()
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
        # ``borrowed`` stays what is closed below: a lent session answers
        # execution_options with itself, and closing that would end it (#3217).
        configured = borrowed
        if isolation_level:
            configured = borrowed.execution_options(
                isolation_level=isolation_level,
            )
        from rey_lib.db.database_query import DatabaseQuery

        operation = DatabaseQuery._current()
        if operation is not None:
            pooled = configured.connection
            operation._bind_native(conn, getattr(pooled, "driver_connection", pooled))
        yield borrowed if isinstance(borrowed, _Lent) else configured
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


def inspect_schema_structure(conn: Any, schema: str, table: str = "") -> dict[str, Any]:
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
        # A named table is read alone: no listing of the schema, and no views.
        only = {"filter_names": [table]} if table else {}
        names = [] if table else inspector.get_table_names(schema=schema)
        # Each fact is read once for the whole schema, not once per table (#3217):
        # one table's opening reads this, and per table it was five queries each.
        read: dict[str, Any] = {}
        if names or table:
            for fact in ("pk_constraint", "foreign_keys", "indexes",
                         "unique_constraints", "check_constraints"):
                read[fact] = getattr(inspector, f"get_multi_{fact}")(schema=schema, **only)

        def of(fact: str, table_name: str) -> Any:
            """One fact's entries for one table."""
            return read[fact].get((schema, table_name)) or []

        if table and (schema, table) in read["pk_constraint"]:
            names = [table]
        tables: list[dict[str, Any]] = []
        for table_name in names:
            pk = read["pk_constraint"].get((schema, table_name)) or {}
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
                    for fk in of("foreign_keys", table_name)
                ],
                "indexes": [
                    {"name": ix.get("name"),
                     "column_names": list(ix.get("column_names") or []),
                     "unique": bool(ix.get("unique", False))}
                    for ix in of("indexes", table_name)
                ],
                "unique_constraints": [
                    {"name": uq.get("name"), "column_names": list(uq.get("column_names") or [])}
                    for uq in of("unique_constraints", table_name)
                ],
                "check_constraints": [
                    {"name": ck.get("name")}
                    for ck in of("check_constraints", table_name)
                ],
            })
        views = [] if table else [{"name": str(name)} for name in inspector.get_view_names(schema=schema)]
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

