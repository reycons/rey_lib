"""A configured database connection, as one shared object.

One ``Connection`` per configured connection, shared by every consumer that
names it. Two subsystems asking for ``control`` receive the same instance, so
the live handle beneath them is the same handle rather than two of them opened
independently.

What it owns
------------
- the connection's name, as immutable identity
- the provider and the resolved configuration
- the live handle, opened lazily on first use and reused after
- ``close``, which is idempotent

What it does not own
--------------------
- procedure maps, control semantics, logging semantics, run or batch identity,
  SQL-operation intent, application behaviour
- provider behaviour. Every operation delegates to the existing ``DBAdapter``,
  which dispatches on ``provider``; nothing about postgres, sqlserver, mysql or
  duckdb is reimplemented here.

Lifetime
--------
Opening is lazy because the previous behaviour opened per call and closed
after: a connection was never held open across an idle stretch, and eagerly
opening every configured connection at launch would connect to databases a run
never touches.

``close`` is deliberately not called by ordinary consumers. A shared object
closed by whoever happened to finish first is a handle pulled out from under
everyone still holding it, which is the failure this sharing otherwise invites.

Who holds it
------------
The runtime, through ``ConnectionOwner``. A context is discovery: it says which
connections are configured and what each one is. It does not carry the objects.

That distinction is the whole of the objectification, and getting it wrong is
what broke the console's database tree. ``shared_connection`` looked the object
up in a dict on the ctx, so sharing was scoped to a ctx rather than to the
runtime: two contexts for one installation held two objects and two handles, and
a context built any other way held none. The Console resolves a fresh context
per request, so every installation-scoped request found nothing and reported the
connection as unconfigured.

A configured connection has one runtime Connection object. Any context capable
of identifying that configured connection resolves to that same object.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Mapping, Optional

from rey_lib.db.db_adapter import DBAdapter
from rey_lib.errors.error_utils import ConfigError

__all__ = [
    "Connection",
    "ConnectionOwner",
    "CONNECTION_ALIASES_ATTR",
    "DATABASE_IDENTITY_ATTR",
    "SIGNED_IN_USER",
    "available_connections",
    "build_connections",
    "connection_owner",
    "call_routine",
    "is_database_connection",
    "is_http_connection",
    "requires_signed_in_user",
    "shared_connection",
    "validate_connection_aliases",
]

# Where a run's connection aliases live on the context. An ordinary ctx
# attribute, deliberately: the pipeline coordinator deep-copies the whole
# context into each step's snapshot, so a map kept here crosses the process
# boundary with the run and a module global would not.
CONNECTION_ALIASES_ATTR = "connection_aliases"

# The provider whose records are HTTP endpoints, not databases. Named here, at
# the dispatch, and nowhere else: a consumer asks is_database_connection.
_HTTP_PROVIDER = "http"
#: Where a governed HTTP job's connection is authoritative; also the namespace
#: the owner holds it under, apart from the declared connections (backlog 838).
_GOVERNED_NAMESPACE = "control.http_adapter"

#: Where a context names the signed-in user its database work is done as (#1578):
#: an opaque identity for one authenticated session -- an identifier, never a
#: secret. An ordinary ctx attribute, as CONNECTION_ALIASES_ATTR is.
DATABASE_IDENTITY_ATTR = "database_identity"
#: The authentication.type a connection record declares when it must authenticate as
#: the signed-in user (#1578). Database-independent: it says who authenticates, not
#: how -- that is each database adapter's native implementation.
SIGNED_IN_USER = "signed_in_user"
#: The namespace a user-context connection is held under, beside its identity.
_USER_NAMESPACE = "user"
#: The authentication a user-managed definition may declare (config.connection_auth):
#: the signed-in user's own credential, or a saved login whose secret stays outside.
_SAVED_CREDENTIALS = "saved_credentials"
_DEFINITION_AUTH_MODES = (SIGNED_IN_USER, _SAVED_CREDENTIALS)
_PRIVATE = "private"
_SHARED = "shared"
_RESTRICTED = "restricted"
_WORKFLOW_CONNECTIONS: ContextVar = ContextVar("workflow_connections", default=None)
#: What a user-managed definition is held under: its id, the unambiguous identity.
_DEFINED_NAMESPACE = "config.connection"
#: The Control binding user-managed definitions are read through (config.p_connection_get,
#: #1617): on the signed-in user's connection, or on Control's own before anyone signs in
#: (#1605: the bootstrap read). An installation without it has none to resolve.
_DEFINITIONS_BINDING = "get_config_connections"

def workflow_connection_names(settings: Mapping[str, Any]) -> frozenset[str]:
    """Read the connection fields supported by existing workflow operations."""
    return frozenset(
        value
        for fields in (settings, settings.get("target"), settings.get("source"), settings.get("load"))
        if isinstance(fields, Mapping)
        for key in ("connection", "connection_name")
        if isinstance(value := fields.get(key), str) and value
    )


@contextmanager
def workflow_connections(ctx: Any, step: Any):
    """Use only connections already configured when the governed step was opened."""
    names = (getattr(step, "initial_connection_names", frozenset())
             & workflow_connection_names(getattr(step, "settings", None) or {}))
    with configured_connection_names(ctx, names):
        yield


@contextmanager
def configured_connection_names(ctx: Any, names: frozenset[str]):
    """Limit lookup to names read by an existing configured runner."""
    token = _WORKFLOW_CONNECTIONS.set((ctx, names))
    try:
        yield
    finally:
        _WORKFLOW_CONNECTIONS.reset(token)


_db = DBAdapter()


class Connection:
    """One configured database connection, opened once and shared."""

    def __init__(self, config: Any, ctx: Any = None,
                 credential: Optional[Callable[[], Any]] = None,
                 requested_role: Optional[str] = None) -> None:
        """Hold a resolved connection config; open nothing yet.

        Parameters
        ----------
        config : Any
            A resolved ``connections[]`` record. Must carry ``name``.
        ctx : Any
            Carried through to the backend so a credential naming an
            environment variable can be read as the connection opens.
        credential : callable, optional
            For a connection that logs in as one signed-in user (#1578): answers
            that user's current credential. Its owner supplies it; nothing else.
        """
        name = getattr(config, "name", None)
        if name is None and isinstance(config, dict):
            name = config.get("name")
        if not name:
            raise ConfigError("connection: a connection config must carry a name.")

        self._name = str(name)
        self._config = config
        self._ctx = ctx
        self._handle: Optional[Any] = None
        self._credential = credential
        self._requested_role = requested_role
        #: When the token the open handle was opened with expires (#1578).
        self._opened_until: Optional[float] = None
        #: Held while the handle is looked for and opened, so callers arriving
        #: together open one. Reentrant: an open that asks for this handle again
        #: on its own thread never waits on itself.
        self._opening = threading.RLock()

    def __repr__(self) -> str:
        state = "open" if self._handle is not None else "closed"
        return f"<Connection {self._name} {self.provider or '?'} {state}>"

    # -- identity -----------------------------------------------------------

    @property
    def name(self) -> str:
        """The configured connection name. Immutable identity."""
        return self._name

    def subject_reference(self) -> dict[str, Any]:
        """This configured connection as a subject (#1955, #2181): its immutable name,
        under the part name every database identity names it by (``connection``)."""
        return {"kind": "connection", "connection": self._name}

    @property
    def provider(self) -> Optional[str]:
        """The configured provider, or None when the config names none."""
        value = getattr(self._config, "provider", None)
        if value is None and isinstance(self._config, dict):
            value = self._config.get("provider")
        return str(value) if value else None

    @property
    def display_name(self) -> Optional[str]:
        """What the connection is shown as (#1624), or None when it declares none.

        Declared by the connection -- the YAML ``display_name`` property, or the
        definition's config.connection.display_name -- and read the way ``provider`` is.
        """
        value = getattr(self._config, "display_name", None)
        if value is None and isinstance(self._config, dict):
            value = self._config.get("display_name")
        return str(value) if value else None

    @property
    def llm(self) -> bool:
        """Whether a language model may be given this connection to query.

        Declared by the connection, because what a connection reaches and under
        whose role is the connection's own fact. Absent means no: a connection
        that has not said an LLM may use it has not said so, and is offered
        nowhere.

        Read the same way ``provider`` is -- the config record travels whole,
        and this asks it one more question.
        """
        value = getattr(self._config, "llm", None)
        if value is None and isinstance(self._config, dict):
            value = self._config.get("llm")
        return bool(value)

    @property
    def show_in_tree(self) -> bool:
        """Whether the Connections tree shows this connection (#1627).

        Declared by the connection -- the YAML ``show_in_tree`` property, or the
        definition's config.connection.show_in_tree -- and read the way ``llm`` is.
        Absent means no: an internal connection, still available to its applications.
        """
        value = getattr(self._config, "show_in_tree", None)
        if value is None and isinstance(self._config, dict):
            value = self._config.get("show_in_tree")
        return bool(value)

    @property
    def config(self) -> Any:
        """The resolved configuration this connection was built from."""
        return self._config

    @property
    def is_open(self) -> bool:
        """Whether a live handle is currently held."""
        return self._handle is not None

    @property
    def requires_signed_in_user(self) -> bool:
        """Whether this connection authenticates as the signed-in user (#1578)."""
        return self._credential is not None

    # -- lifecycle ----------------------------------------------------------

    def handle(self) -> Any:
        """Return the live handle, opening it on first use.

        Reused on every later call, which is the point of sharing the object:
        repeated operations against one configured connection do not each open
        their own. Looking for it and opening it are one step (#3172): the lock
        is this connection's alone, and nothing done through the handle holds it.
        """
        with self._opening:
            return self._held_handle()

    def _held_handle(self) -> Any:
        """The body of ``handle``, run under this connection's opening lock."""
        if self._credential is None:
            if self._handle is None:
                self._handle = _db.get_connection(self._config, ctx=self._ctx)
            return self._handle
        # A user-context connection (#1578): a handle opened with a token that has
        # since expired is closed, never reused; the next one opens with the
        # credential current now. Asking for it first refuses a withdrawn identity.
        current = self._credential()
        if self._handle is not None and self._opened_until is not None \
                and time.time() >= self._opened_until:
            self.close()
        if self._handle is None:
            # The login is the requested role, or the user's own authorized database role
            # (#1617) -- never the record's username.
            self._handle = _db.get_connection(
                self._config, ctx=self._ctx, credential=self._credential,
                role=(self._requested_role if self._requested_role is not None
                      else _authorized_role(self._name, current)),
            )
            self._opened_until = current.expires_at
        return self._handle

    def close(self) -> None:
        """Close the live handle if one is open. Safe to call more than once.

        Owned by runtime shutdown, not by consumers: this object is shared, and
        an individual consumer closing it would take the handle away from every
        other holder.
        """
        handle, self._handle = self._handle, None
        self._opened_until = None
        if handle is None:
            return
        try:
            handle.close()
        except Exception:  # noqa: BLE001 — a failed close must not mask shutdown.
            pass

    def release_idle(self) -> bool:
        """End the physical session the handle holds idle, keeping the handle (#1309).

        The logical connection stays open and shared; the next operation checks
        a fresh session out. A session a cursor or transaction still holds is
        never ended. A handle that holds no session, or one with no notion of
        an idle session (DuckDB, HTTP), answers False.
        """
        handle = self._handle
        releaser = getattr(handle, "release_idle", None)
        if handle is None or not callable(releaser):
            return False
        # logs reaches the control layer, which uses this module.
        from rey_lib.logs import AppLogger  # noqa: PLC0415

        AppLogger(__name__).debug("connection: releasing the idle session of %s", self._name)
        return bool(releaser())


    # -- user-managed definitions (config.user_and_connection_domain_objects) -----
    #
    # A user-managed connection is a definition in config.connection with its
    # authentication in config.connection_auth, belonging to an installation and
    # owned by a Rey user, with private or shared visibility. Signed-in access
    # follows the database read procedure. Definitions use Control's named methods,
    # never directly. A definition is a row of config.connection_vw; record_of turns
    # it into the connection record ConnectionOwner opens, exactly as a declared one.
    # credential_ref is a reference the shared SecretResolver resolves -- never a
    # password -- and no projection of a definition carries it.

    @staticmethod
    def definition(control: Any, connection: Any,
                   connection_id: int) -> Optional[dict[str, Any]]:
        """The definition ``connection_id``, from the available connections; else None.

        ``connection`` is the signed-in user's own: the database knows the user from it.
        The row with that id is selected from config.p_connection_get's answer (#1617).
        """
        return next((row for row in Connection.available(control, connection)
                     if row.get("connection_id") == int(connection_id)), None)

    @staticmethod
    def available(control: Any, connection: Any) -> list[dict[str, Any]]:
        """The available definitions in Control's installation (config.p_connection_get).

        Read on the signed-in user's own ``connection`` (#1617). User-specific filtering
        is the procedure's, added there later.
        """
        return [row for row in control.config_connection_rows(connection)
                if row.get("visibility") != _RESTRICTED]

    @staticmethod
    def listed(control: Any) -> list[dict[str, Any]]:
        """Every definition in Control's installation, read on Control's own connection.

        The bootstrap read (#1605), config.p_connection_get (#1617): no signed-in user is
        involved, so nothing here says who may use a row -- the caller applies the
        startup rule.
        """
        return control.config_connection_list()

    @staticmethod
    def save(control: Any, connection: Any, *, name: str, provider: str,
             host: Optional[str] = None, database_name: Optional[str] = None,
             auth_mode: Optional[str] = None, connection_id: Optional[int] = None,
             port: Optional[int] = None, visibility: str = _PRIVATE,
             username: Optional[str] = None, credential_ref: Optional[str] = None,
             llm: Optional[bool] = None,
             display_name: Optional[str] = None,
             show_in_tree: Optional[bool] = None,
             notes: Optional[str] = None,
             provider_configuration: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        """A definition saved through config.p_connection_save (#1617); the stored row.

        ``connection_id`` None: a new definition in Control's installation, owned by the
        user the database knows ``connection`` as; ``llm`` and ``show_in_tree`` false
        unless stated (#1615, #1627). Otherwise the owner's change to that definition, its
        authentication and its visibility -- the database refuses anyone but the owner;
        ``llm`` None keeps the current value, and so do ``display_name`` None (#1624),
        ``show_in_tree`` None (#1627) and ``notes`` None (#1629). ``notes`` says what the
        connection is used for, the authentication it should use, and why.
        ``provider_configuration`` (#1628) is the provider's own declared properties,
        stored exactly as given; None keeps the current value ({} on a new definition).
        ``host`` and ``database_name`` may be None where the provider has none. An
        ``auth_mode`` is stored as before; None declares no login on a new definition and
        leaves an existing definition's authentication unchanged.

        Raises:
            ConfigError: When visibility or the authentication mode is invalid.
        """
        if visibility not in (_PRIVATE, _SHARED, _RESTRICTED):
            raise ConfigError(f"Connection visibility must be private, shared, or restricted, got {visibility!r}.")
        if auth_mode is not None:
            _check_auth_mode(auth_mode)
        return control.save_config_connection(connection, {
            "connection_id": None if connection_id is None else int(connection_id),
            "name": name, "visibility": visibility, "provider": provider, "host": host,
            "port": port, "database_name": database_name, "auth_mode": auth_mode,
            "username": username, "credential_ref": credential_ref,
            "llm": None if llm is None else bool(llm),
            "display_name": display_name,
            "show_in_tree": None if show_in_tree is None else bool(show_in_tree),
            "notes": notes,
            "provider_configuration": (None if provider_configuration is None
                                       else dict(provider_configuration)),
        })

    @staticmethod
    def delete(control: Any, connection: Any, connection_id: int) -> dict[str, Any]:
        """The owner's deletion of a definition and its authentication; the deleted row."""
        return control.delete_config_connection(connection, int(connection_id))

    @staticmethod
    def record_of(definition: Any) -> Any:
        """The connection record a definition opens as -- the shape a declared one has.

        signed_in_user: the signed-in user's own credential, requesting the
        definition's ``username`` as its role where it names one. saved_credentials:
        the configured login, its ``password`` the credential reference. No
        authentication row (#1628): the definition declares no login, as a declared
        connection without username and password does (a DuckDB file, a BigQuery
        project, an HTTP endpoint whose own ``auth`` travels in its provider
        configuration). ``provider_configuration`` (#1628) carries the provider's own
        properties exactly as they were declared (BigQuery's project, an HTTP
        endpoint's base_url, headers, auth and timeout) into the record.

        Raises:
            ConfigError: When the definition declares an unknown authentication mode.
        """
        from types import SimpleNamespace  # noqa: PLC0415

        row = dict(definition)
        mode = row.get("auth_mode")
        if mode is not None:
            _check_auth_mode(mode)
        provider_configuration = dict(row.get("provider_configuration") or {})
        fields: dict[str, Any] = {
            # The provider's own declared properties first: the definition's columns
            # below answer for the properties every connection shares.
            **provider_configuration,
            "name": row["name"], "provider": row["provider"],
            **({"host": row["host"]} if row.get("host") is not None else {}),
            **({"database": row["database_name"]} if row.get("database_name") is not None else {}),
            **({"port": row["port"]} if row.get("port") is not None else {}),
            # The definition's own llm (#1615): Connection.llm reads it as it reads a
            # declared connection's.
            "llm": row.get("llm") is True,
            # What it is shown as (#1624): Connection.display_name reads it as it reads
            # a declared connection's.
            **({"display_name": row["display_name"]} if row.get("display_name") else {}),
            # Whether the Connections tree shows it (#1627): Connection.show_in_tree reads it
            # as it reads a declared connection's.
            "show_in_tree": row.get("show_in_tree") is True,
        }
        if mode == SIGNED_IN_USER:
            fields["authentication"] = SimpleNamespace(type=SIGNED_IN_USER)
            if row.get("username"):
                fields["username"] = row["username"]
        elif mode is not None:
            fields["username"] = row["username"]
            fields["password"] = row["credential_ref"]
        return SimpleNamespace(**fields)

    @staticmethod
    def projection_of(definition: Any) -> dict[str, Any]:
        """A definition as a surface draws it, without server-side credential material."""
        return {key: value for key, value in dict(definition).items()
                if key not in ("credential_ref", "provider_configuration")}


class ConnectionOwner:
    """Holds one Connection per configured connection, for the runtime.

    The authority the objectification intended. A caller names a connection and
    receives the object for it; whether that object already existed is this
    object's business and nobody else's.

    Identity is the *configured* connection -- the installation config it was
    declared in, and its name within that config. Not the endpoint: two
    installations that each configure ``Rey Apps`` against one database are two
    configured connections, and collapsing them would be deduplication the
    configuration model never asked for. Not the bare name, which means
    different databases in different installations. Not the context object,
    because a context is not an identity -- it is one of several ways to arrive
    at the same one.

    Nothing is opened here. ``Connection`` opens lazily on first use, so holding
    one costs nothing until somebody works through it.

    **THE USER CONTEXT** (#1578). Every interactive database connection
    authenticates as the actual signed-in user, with its database system's own
    authentication. Whether a connection must is this owner's decision: its record
    declares ``authentication.type: 'signed_in_user'`` (``SIGNED_IN_USER``). How is
    the database adapter's native implementation, given the user's credential; an
    adapter that implements none refuses it, so the connection fails -- it is
    never opened with saved credentials instead. This owner names no database
    mechanism. Such a connection authenticates with the signed-in user's own
    credential, never a saved login, and requests the role its record names
    (``username``) or the caller passes (``role``); the database decides whether
    that user may use it. It resolves only for a context naming that user
    (``DATABASE_IDENTITY_ATTR``), is held per user and requested role -- two users
    never share one -- and opens with the credential presented for that user
    (``present``). A
    context naming no user, or a user with no credential presented, is refused:
    there is no fallback to another login. ``withdraw`` ends the user's
    connections and forgets the credential. Every other record -- the automation
    context, with its saved credentials -- is held exactly as before.
    """

    def __init__(self) -> None:
        """Hold nothing yet."""
        self._owned: dict[tuple[str, ...], Connection] = {}
        #: Each held governed connection's definition, to check the next asker
        #: against (backlog 838). Never a value read from the environment.
        self._definitions: dict[tuple[str, ...], dict[str, Any]] = {}
        #: Each signed-in user's current database credential, by identity (#1578).
        self._credentials: dict[str, Any] = {}
        #: Who is told each user's credential as it is presented and withdrawn.
        self._watchers: dict[str, list[Callable[[Any], None]]] = {}
        self._guard = threading.Lock()
        #: One lock per held key, held from the look for it to its holding, so
        #: callers arriving together create one (#3172). Lock order: a key's
        #: lock, then ``_guard``; never the reverse, and never two keys'.
        self._creating: dict[tuple[str, ...], threading.Lock] = {}

    def _creation(self, key: tuple[str, ...]) -> threading.Lock:
        """The lock creating ``key`` is done under; unrelated keys never share one."""
        with self._guard:
            return self._creating.setdefault(key, threading.Lock())

    def __repr__(self) -> str:
        return f"<ConnectionOwner {len(self._owned)} held>"

    @property
    def name(self) -> str:
        """A label for runtime collection reporting."""
        return "connections"

    def bootstrap(self, ctx: Any) -> Optional[Connection]:
        """Open a fresh canonical Connection for installation initialization."""
        record = _connection_definitions(ctx).get("bootstrap")
        return Connection(record, ctx=ctx) if record is not None else None

    def runtime_control(self, ctx: Any, name: str, definition: dict[str, Any]) -> Connection:
        """Hold the installation's database-backed Control connection by definition ID."""
        key = (_config_identity(ctx), f"{_DEFINED_NAMESPACE}:{definition['connection_id']}")
        return self._held(ctx, key, name, "", Connection.record_of(definition))

    def resolve(
        self, ctx: Any, name: str, definition: Optional[dict[str, Any]] = None,
        *, role: Optional[str] = None,
    ) -> Connection:
        """Return the Connection for the named configured connection.

        Built from the definition ``ctx`` carries the first time it is asked
        for, and returned as-is afterwards.

        **A GOVERNED HTTP CONNECTION** (backlog 838) is handed in as
        ``definition`` -- a governed job's connection record, authoritative in
        ``control.http_adapter`` -- rather than declared in ``connections``. It
        is held in a namespace of its own, so it never collides with a declared
        connection of the same name, and is never translated as a declared name
        is. Asked again with an equal definition, the held one is returned; with
        a different one, it is refused: two governed jobs naming one connection
        must agree on what it is.

        Parameters
        ----------
        ctx : Any
            A context that can identify the configured connection. Used for
            discovery -- its ``connections`` list and its ``config_path`` -- and
            carried into the Connection so a credential naming an environment
            variable can be read as the handle opens.
        name : str
            The connection's name within that configuration.
        definition : dict, optional
            A governed job's connection record. None resolves a declared one.
        role : str, optional
            Requested execution role for a signed-in-user connection. Omitted,
            the configured username is used. This is a request, not an
            authorization decision; the database authorizes it. Connections are
            held separately for each user, configured name and requested role.

        Raises
        ------
        ConfigError
            When no name is given, the configuration declares none by that
            name, or a governed definition disagrees with the one held.
        AccessRefused
            When whoever the work is for is not a person, and the connection
            neither logs in as them nor declares ``llm`` (#3284).
        """
        return self._resolved(ctx, name, definition, role=role, requester=_requester(ctx))

    def internal(self, ctx: Any, name: str) -> Connection:
        """A connection Control needs for its own work, whoever that is for (#3284).

        The one it is reached through, on which it runs its own bound routines and never
        a requester's statement, and one it only reads the database name of. For Control
        alone: ``resolve`` refuses the same name to an AI by its definition, as any other.
        """
        return self._resolved(ctx, name)

    def _resolved(
        self, ctx: Any, name: str, definition: Optional[dict[str, Any]] = None,
        *, role: Optional[str] = None, requester: Any = None,
    ) -> Connection:
        """What ``resolve`` answers, refused where ``requester`` is given and may not use it."""
        if not name:
            raise ConfigError("connection: no connection name was given.")
        if definition is not None:
            if role is not None:
                raise ConfigError("A requested database role applies only to a "
                                  "signed-in-user database connection.")
            _require_open_to(requester, str(name), definition)
            return self._governed(ctx, str(name), definition)

        # Translate BEFORE the cache key is built. The contract above is that
        # naming a connection yields the object every other consumer of that
        # name already holds; keying on the requested name would build a second
        # Connection over one definition, and two handles where the estate
        # guarantees one.
        name = _effective_connection_name(ctx, name)
        definitions = _connection_definitions(ctx)
        if "bootstrap" in definitions and name in ("bootstrap", "control"):
            raise ConfigError(f"connection: '{name}' is reserved for installation internals.")

        key = (_config_identity(ctx), str(name))
        record = definitions.get(str(name))
        if record is not None:
            # Asked every time: what is held was built for whoever asked first (#3284).
            _require_open_to(requester, str(name), record)
        held = self._owned.get(key)
        if held is not None and role is None:
            return held
        identity = _database_identity(ctx)

        if record is None:
            # Declared first: the installation's connections (system connections)
            # answer before anything else. Only a name they do not declare is looked
            # for among the signed-in user's user-managed definitions -- held under
            # the definition's id, its unambiguous identity.
            defined = self._defined(ctx, str(name), identity)
            if defined is None:
                raise ConfigError(
                    f"connection: '{name}' is not configured. Known connections: "
                    f"{', '.join(sorted(definitions)) or 'none'}."
                )
            # The definition was just read; what is held for it is answered only while
            # it was built from that same definition (_held, #1611).
            record, key = defined
            _require_open_to(requester, str(name), record)
        return self._held(ctx, key, str(name), identity, record, role=role)

    def present(self, identity: str, credential: Any) -> None:
        """Hold ``credential`` as the signed-in user ``identity``'s, replacing any before.

        Called by whoever holds the user's authentication -- the BFF for its
        sessions, the attached end of a launched application's channel -- and on
        every refresh. Connections already held for the user open their next
        session with it.

        Raises:
            ConfigError: When no identity or no credential is given.
        """
        if not identity or credential is None:
            raise ConfigError("connection: a user credential needs an identity and a credential.")
        with self._guard:
            self._credentials[str(identity)] = credential
            watchers = list(self._watchers.get(str(identity), ()))
        for watcher in watchers:
            watcher(credential)

    def watch(self, identity: str, watcher: Callable[[Any], None]) -> Callable[[], None]:
        """Tell ``watcher`` the user ``identity``'s credential, now and whenever it changes.

        Told the credential presented now, if any, then each one presented after,
        and None when it is withdrawn. For whoever carries the user's credential on
        to where it is used -- a launcher, to the application it launched (#1578).
        Answers the call that stops the telling.
        """
        identity = str(identity or "")
        with self._guard:
            self._watchers.setdefault(identity, []).append(watcher)
            current = self._credentials.get(identity)

        def unwatch() -> None:
            with self._guard:
                held = self._watchers.get(identity, [])
                if watcher in held:
                    held.remove(watcher)
                if not held:
                    self._watchers.pop(identity, None)

        if current is not None:
            watcher(current)
        return unwatch

    def withdraw(self, identity: str) -> int:
        """End every connection held for ``identity`` and forget its credential.

        Called when the user's session ends -- sign-out, expiry, revocation. A
        connection asked for afterwards is refused until a credential is
        presented again. Returns how many connections were ended.
        """
        identity = str(identity or "")
        with self._guard:
            self._credentials.pop(identity, None)
            ended = [key for key in self._owned
                     if len(key) == 5 and key[2] == _USER_NAMESPACE and key[3] == identity]
            held = [self._owned.pop(key) for key in ended]
            watchers = list(self._watchers.get(identity, ()))
        for connection in held:
            connection.close()
        for watcher in watchers:
            watcher(None)
        return len(held)

    def _credential(self, identity: str) -> Any:
        """The credential presented for ``identity``.

        Raises:
            ConfigError: When none is presented -- never answered with another.
        """
        with self._guard:
            credential = self._credentials.get(identity)
        if credential is None:
            raise ConfigError(
                "connection: no database credential is presented for the signed-in user; "
                "a connection that logs in as the user cannot open without one."
            )
        return credential

    def _defined(self, ctx: Any, name: str,
                 identity: str) -> Optional[tuple[Any, tuple[str, ...]]]:
        """The user-managed definition ``name`` names, and its key.

        One read (config.p_connection_get, #1617) on one of two connections, never
        mixed; a lookup already in progress on this thread answers nothing.

        - A connection named by the current governed workflow scope: read its
          shared or restricted definition through Control, independently of the
          signed-in user's configuration connection. Its own authentication is
          retained when the canonical Connection is opened.
        - A signed-in user, where the installation declares its signed-in
          configuration connection: read on that connection
          (``configuration_connection``), so the database knows the requesting user
          from the session. The definitions are the installation's available ones, as
          the procedure answers them (its user-specific filtering is added there later).
        - Otherwise -- startup, before anyone signs in (#1605): read on the shared
          Control's own connection. Only shared definitions resolve here; a private one
          belongs to its owner and is never served without that user.

        None where the read is not bound or no definition of that name answers.

        Raises:
            ConfigError: When more than one definition has that name -- refused,
                never one owner's chosen; its id is unambiguous.
        """
        scope = _WORKFLOW_CONNECTIONS.get()
        if scope is not None and scope[0] is ctx and name in scope[1]:
            named = self._configured_definitions(ctx, name)
        else:
            named = [row for row in self._visible_definitions(ctx, identity)
                     if row.get("name") == name]
        if not named:
            return None
        if len(named) > 1:
            ids = ", ".join(str(row.get("connection_id")) for row in named)
            raise ConfigError(
                f"connection: '{name}' names more than one connection you may use "
                f"(connection ids {ids}); name it by its id."
            )
        row = named[0]
        return (Connection.record_of(row),
                (_config_identity(ctx), f"{_DEFINED_NAMESPACE}:{row['connection_id']}"))

    def _configured_definitions(self, ctx: Any, name: str, *, visibility: str | None = None):
        control = getattr(ctx, "shared_control", None)
        if control is None or not control.binds(_DEFINITIONS_BINDING) or name in ("bootstrap", "control"):
            return []
        return [row for row in Connection.listed(control)
                if row.get("name") == name
                and row.get("visibility") in (_SHARED, _RESTRICTED)
                and (visibility is None or row.get("visibility") == visibility)]

    def configured_consumer(self, ctx: Any, name: str) -> Connection:
        """Resolve a connection named by an application's own configuration."""
        rows = self._configured_definitions(ctx, name)
        if len(rows) != 1:
            raise ConfigError(f"connection: expected one configured application connection '{name}'.")
        row = rows[0]
        key = (_config_identity(ctx), f"{_DEFINED_NAMESPACE}:{row['connection_id']}")
        return self._held(ctx, key, name, _database_identity(ctx), Connection.record_of(row))

    def ai_available(self, ctx: Any) -> dict[str, Any]:
        """Resolve the connections already enabled for the AI application's SQL tools."""
        general = self.available(ctx)
        available = {name: conn for name, conn in general.items() if conn.llm}
        declared = _connection_definitions(ctx)
        control = getattr(ctx, "shared_control", None)
        if control is None or not control.binds(_DEFINITIONS_BINDING):
            return available
        rows = Connection.listed(control)
        for row in rows:
            if row.get("visibility") != _RESTRICTED or row.get("llm") is not True:
                continue
            name = row["name"]
            if name in general or name in declared or name in ("bootstrap", "control"):
                continue
            if sum(candidate.get("name") == name for candidate in rows) != 1:
                continue
            record = Connection.record_of(row)
            identity = _database_identity(ctx)
            if not identity and _requires_signed_in_user(record):
                continue
            key = (_config_identity(ctx), f"{_DEFINED_NAMESPACE}:{row['connection_id']}")
            available[name] = self._held(ctx, key, name, identity, record)
        return available

    def _owner_row(self, control: Any, identity: str) -> Optional[dict[str, Any]]:
        """The config.user_vw row of the Rey user holding ``identity``, or None."""
        if not identity or not control.binds("find_user"):
            return None
        credential = self._credential(identity)
        if not credential.subject:
            return None
        return control.connection_owner_for_identity(credential.issuer, credential.subject) or None

    def _owner_id(self, control: Any, identity: str) -> Optional[int]:
        row = self._owner_row(control, identity)
        return row.get("user_id") if row else None

    def user(self, ctx: Any) -> Optional[dict[str, Any]]:
        """The config.user_vw row of the context's signed-in user (#2766), or None.

        Resolved exactly as a private connection's owner is (``_owner_row``): the
        credential presented for the context's database identity, its issuer and
        subject, through config.f_user_find to the one Rey user who holds that
        identity. None where the context names no signed-in user, no credential is
        presented for it, or the identity belongs to no Rey user -- never guessed.
        """
        identity = _database_identity(ctx)
        control = getattr(ctx, "shared_control", None)
        if not identity or control is None:
            return None
        # Only an identity whose credential is presented is looked up.
        with self._guard:
            presented = identity in self._credentials
        return self._owner_row(control, identity) if presented else None

    def user_id(self, ctx: Any) -> Optional[int]:
        """The config.user the context's signed-in user is (#2045), or None.

        The ``user_id`` of the row ``user`` answers.
        """
        row = self.user(ctx)
        return row.get("user_id") if row else None

    def _visible_definitions(self, ctx: Any, identity: str) -> list[dict[str, Any]]:
        """The user-managed definitions this context may use, as rows of config.connection_vw.

        The one place the read ``_defined`` describes is made: for a signed-in user,
        config.p_connection_get's answer on the user's configuration connection, as it
        is; otherwise the shared ones, read on the shared Control's own connection (the
        startup rule). Empty where the read is not bound, or while a read is already in
        progress on this thread.
        """
        control = getattr(ctx, "shared_control", None)
        binds = getattr(control, "binds", None)
        if (not callable(binds) or getattr(_RESOLVING, "active", False)
                or not binds(_DEFINITIONS_BINDING)):
            return []
        _RESOLVING.active = True
        try:
            if identity:
                configuration = self.configuration_connection(ctx)
                if configuration is None:
                    return []
                rows = Connection.available(control, configuration)
            else:
                rows = Connection.listed(control)
            private = [row for row in rows if row.get("visibility") == _PRIVATE]
            owner_id = self._owner_id(control, identity) if private else None
            return [row for row in rows if row.get("visibility") == _SHARED
                    or (row.get("visibility") == _PRIVATE and owner_id is not None
                        and row.get("owner_user_id") == owner_id)]
        finally:
            _RESOLVING.active = False

    def available(self, ctx: Any) -> dict[str, Any]:
        """Every connection this context may use, by name, none of them opened (#1605).

        The YAML bootstrap connection used by Control is omitted from this listing.
        The installation's other declared connections come first. YAML is authoritative for
        what it declares, bootstrap and system connections among them -- exactly as
        ``build_connections`` holds them: a signed-in-user record only where the
        context names a user. Then the user-managed definitions this context may use
        (``_visible_definitions``: config.p_connection_get's answer for a signed-in
        user, or shared definitions with no one signed in), each under its name where that name is not
        declared and no other usable definition shares it -- an ambiguous name
        resolves to none, so it is listed as none. Each is the same object
        ``resolve`` answers for it, held by this owner; nothing opens until used.
        What ``resolve`` would refuse whoever the work is for is not listed (#3284).

        Raises:
            ConfigError: As ``resolve`` does for a declared connection.
        """
        requester = _requester(ctx)
        identity = _database_identity(ctx)
        declarations = _connection_definitions(ctx)
        control = getattr(ctx, "control", None)
        control_name = control.get("connection") if isinstance(control, dict) else getattr(control, "connection", None)
        internal = {control_name}
        if "bootstrap" in declarations:
            internal.update(("bootstrap", "control"))
        found: dict[str, Any] = {
            name: self.resolve(ctx, name)
            for name, record in declarations.items()
            if name not in internal and (identity or not _requires_signed_in_user(record))
            and _open_to(requester, record)
        }
        rows = self._visible_definitions(ctx, identity)
        counts: dict[str, int] = {}
        for row in rows:
            counts[str(row.get("name") or "")] = counts.get(str(row.get("name") or ""), 0) + 1
        for row in rows:
            name = str(row.get("name") or "")
            if not name or name in internal or name in found or counts[name] != 1:
                continue
            record = Connection.record_of(row)
            if not identity and _requires_signed_in_user(record):
                continue
            if not _open_to(requester, record):
                continue
            key = (_config_identity(ctx), f"{_DEFINED_NAMESPACE}:{row['connection_id']}")
            found[name] = self._held(ctx, key, name, identity, record)
        return found

    def _held(self, ctx: Any, key: tuple[str, ...], name: str, identity: str,
              record: Any, *, role: Optional[str] = None) -> Any:
        """The object held under ``key`` for ``record``, built on first use and never opened.

        The one construction ``resolve`` and ``available`` share: a signed-in-user
        record per user, an HTTP endpoint as an HttpConnection, any other as a
        Connection.

        A held object built from a different record -- a user-managed definition
        changed since (#1611) -- is replaced (``_replaced``).

        Raises:
            ConfigError: When a role is requested for a record that is not signed-in.
        """
        if _requires_signed_in_user(record):
            return self._user_connection(ctx, key, name, identity, record, role=role)
        if role is not None:
            raise ConfigError("A requested database role applies only to a "
                              "signed-in-user database connection.")
        with self._creation(key):
            with self._guard:
                held = self._owned.get(key)
            if held is not None and _built_from(held, key, record):
                return held
            # AN HTTP ENDPOINT IS A CONNECTION TOO, declared in the same list and
            # held by the same owner -- only the object differs. Imported here so
            # rey_lib.web_utils is never an import-time dependency of rey_lib.db.
            if _provider_of(record) == _HTTP_PROVIDER:
                from rey_lib.web_utils import HttpConnection  # noqa: PLC0415

                built: Any = HttpConnection(record, ctx=ctx)
            else:
                built = Connection(record, ctx=ctx)
            with self._guard:
                self._owned[key] = built
        _replaced(held)
        return built

    def configuration_connection(self, ctx: Any) -> Optional[Connection]:
        """Resolve the installation's configuration connection as its signed-in user."""
        definitions = _connection_definitions(ctx)
        names = sorted(declared for declared, record in definitions.items()
                       if _requires_signed_in_user(record))
        if len(names) > 1:
            raise ConfigError(
                "connection: the installation declares more than one signed-in-user "
                f"connection ({', '.join(names)}); none is chosen to look up a "
                "user-managed connection."
            )
        if names:
            return self.resolve(ctx, names[0])
        identity = _database_identity(ctx)
        if not identity:
            return None
        control = getattr(ctx, "shared_control", None)
        if control is None or not control.binds(_DEFINITIONS_BINDING):
            return None
        rows = [row for row in Connection.listed(control)
                if row.get("visibility") == _SHARED
                and row.get("auth_mode") == SIGNED_IN_USER
                and row.get("name") not in definitions
                and row.get("name") not in ("bootstrap", "control")]
        if not rows:
            return None
        if len(rows) != 1:
            raise ConfigError("connection: more than one shared signed-in-user configuration definition.")
        row = rows[0]
        key = (_config_identity(ctx), f"{_DEFINED_NAMESPACE}:{row['connection_id']}")
        return self._held(ctx, key, row["name"], identity, Connection.record_of(row))

    def _user_connection(self, ctx: Any, key: tuple[str, ...], name: str, identity: str,
                         record: Any, *, role: Optional[str] = None) -> Connection:
        """The connection ``identity`` holds for the user-authenticated ``record``.

        The record identifies the database endpoint; the login is the signed-in user's
        own authorized database role (#1617) -- the one role Keycloak assigned the user,
        as their credential carries it, chosen as the connection opens -- unless the
        caller requests one. The record's username is never the login of a signed-in
        connection.

        Raises:
            ConfigError: When the context names no signed-in user, or a requested role
                is not a role name.
        """
        if not identity:
            raise ConfigError(
                f"connection: '{name}' authenticates as the signed-in user, and this "
                "context names no signed-in user. It is never opened under another login."
            )
        if role is not None and (not isinstance(role, str) or not role):
            raise ConfigError("A requested database role must be a nonempty role name.")
        # Without a requested role the login is the user's own authorized role, read from
        # their current credential as the connection opens (Connection.handle).
        user_key = key + (_USER_NAMESPACE, identity, role or "")
        with self._creation(user_key):
            with self._guard:
                held = self._owned.get(user_key)
            if held is not None and _built_from(held, user_key, record):
                return held
            built = Connection(record, ctx=ctx, credential=lambda: self._credential(identity),
                               requested_role=role)
            with self._guard:
                self._owned[user_key] = built
        _replaced(held)
        return built

    def _governed(self, ctx: Any, name: str, definition: dict[str, Any]) -> Any:
        """The held HttpConnection for one governed connection definition."""
        key = (_config_identity(ctx), _GOVERNED_NAMESPACE, name)
        wanted = dict(definition)
        with self._creation(key):
            with self._guard:
                held = self._owned.get(key)
                agreed = self._definitions.get(key)
            if held is None:
                from rey_lib.web_utils import HttpConnection  # noqa: PLC0415

                built = HttpConnection({**wanted, "name": name}, ctx=ctx)
                with self._guard:
                    self._owned[key] = built
                    self._definitions[key] = wanted
                return built
        # A held definition never changes, so it is compared, and the refusal
        # said, outside the locks.
        differing = sorted(
            field for field in set(wanted) | set(agreed)
            if wanted.get(field) != agreed.get(field)
        )
        if differing:
            # logs reaches the control layer, which uses this module.
            from rey_lib.logs import AppLogger  # noqa: PLC0415

            AppLogger(__name__).debug(
                "connection: refused -- governed connection %s asked for with differing %s",
                name, ", ".join(differing),
            )
            raise ConfigError(
                f"connection: governed connection '{name}' is already held with a "
                f"different definition ({', '.join(differing)} differ). Every governed "
                f"job naming one connection must agree on it."
            )
        return held

    def close(self) -> None:
        """Close every connection held, and hold none.

        The last close, called by the boundary that owns runtime shutdown. One
        failure does not stop the rest -- the alternative is that a single
        broken handle leaves the others open.
        """
        with self._guard:
            held, self._owned = list(self._owned.values()), {}
            self._definitions = {}
            self._credentials = {}
            self._watchers = {}
        for connection in held:
            connection.close()

    def release_idle(self) -> int:
        """End every idle physical session held, keeping every connection (#1309).

        Called by the common runtime at the point a process waits for its next
        work; never by an application. Returns how many sessions were ended.
        """
        released = 0
        for connection in list(self._owned.values()):
            releaser = getattr(connection, "release_idle", None)
            if callable(releaser) and releaser():
                released += 1
        return released


#: Set while a user-managed definition is being read on this thread: the read goes
#: through the signed-in user's configuration connection, and a name that
#: connection's own resolution misses must not start a second lookup inside the first.
_RESOLVING = threading.local()


def _authorized_role(name: str, credential: Any) -> str:
    """The one database role the signed-in user is authorized for, as their credential carries it.

    Keycloak assigns it (#1587) and the access token carries it; PostgreSQL's validator
    admits the login only where the token does (#1617).

    Raises:
        ConfigError: When the user holds no authorized database role, or more than one --
            one is never chosen for them.
    """
    authorized = tuple(getattr(credential, "database_roles", ()) or ())
    if not authorized:
        raise ConfigError(
            f"connection: '{name}' logs in as the signed-in user's database role, and the "
            "signed-in user holds none."
        )
    if len(authorized) > 1:
        raise ConfigError(
            f"connection: '{name}': the signed-in user holds {len(authorized)} database "
            "roles and none is requested; one is never chosen for them."
        )
    return str(authorized[0])


def _check_auth_mode(auth_mode: Any) -> None:
    """Refuse an authentication mode a user-managed definition may not declare.

    Raises:
        ConfigError: When ``auth_mode`` is not signed_in_user or saved_credentials.
    """
    if auth_mode not in _DEFINITION_AUTH_MODES:
        raise ConfigError(
            f"A connection definition authenticates as one of {', '.join(_DEFINITION_AUTH_MODES)}; "
            f"not {auth_mode!r}."
        )


_OWNER = ConnectionOwner()


def _built_from(held: Any, key: tuple[str, ...], record: Any) -> bool:
    """Whether ``held`` still answers for ``record`` (#1611).

    A declared connection's record is the installation's, fixed for the process:
    what is held answers. A user-managed definition (``config.connection:<id>``) is
    read again on every resolution; what is held answers only while it was built
    from that same definition.
    """
    if len(key) < 2 or not str(key[1]).startswith(f"{_DEFINED_NAMESPACE}:"):
        return True
    return getattr(held, "config", None) == record


def _replaced(held: Any) -> None:
    """Let go of a connection a changed definition replaced (#1611).

    Not closed: whoever is working through it keeps it until done. Only the
    session it holds idle is ended; it is no longer handed out.
    """
    releaser = getattr(held, "release_idle", None)
    if callable(releaser):
        releaser()


def connection_owner() -> ConnectionOwner:
    """Return the runtime's connection owner."""
    return _OWNER


def _config_identity(ctx: Any) -> str:
    """Return the configuration a context was built from.

    ``config_path`` is set on every context built from a path, which is both
    ways one is built, so it identifies the installation without a second
    vocabulary for saying which one this is.
    """
    return str(getattr(ctx, "config_path", "") or "")


def _database_identity(ctx: Any) -> str:
    """The signed-in user a context's database work is done as; empty for none (#1578)."""
    return str(getattr(ctx, DATABASE_IDENTITY_ATTR, "") or "")


def _requires_signed_in_user(record: Any) -> bool:
    """Whether ``record`` must authenticate as the signed-in user (#1578): this owner's rule.

    Its declaration alone decides it -- ``authentication.type: 'signed_in_user'`` --
    never what a database adapter can do.
    """
    auth = getattr(record, "authentication", None)
    if auth is None and isinstance(record, dict):
        auth = record.get("authentication")
    kind = getattr(auth, "type", None)
    if kind is None and isinstance(auth, dict):
        kind = auth.get("type")
    return str(kind or "").strip().lower() == SIGNED_IN_USER


def _requester(ctx: Any) -> Any:
    """Who the work done through ``ctx`` is for (#3283)."""
    from rey_lib.requester import Requester  # noqa: PLC0415 -- logs reaches this module

    return Requester.of(ctx)


def _open_to(requester: Any, record: Any) -> bool:
    """Whether ``requester`` may use the connection ``record`` defines (#3284): the one rule.

    A person, and the installation's own work, may use any. Anyone else uses one that
    logs in as themselves, where the database decides what they reach, or one its
    definition declares ``llm``: true and nothing else that merely reads as true.
    """
    if requester is None or not requester.restricted or _requires_signed_in_user(record):
        return True
    declared = record.get("llm") if isinstance(record, dict) else getattr(record, "llm", None)
    return declared is True


def _require_open_to(requester: Any, name: str, record: Any) -> None:
    """Refuse, and record, a connection that is not open to ``requester``.

    Raises:
        AccessRefused: When it is not.
    """
    if _open_to(requester, record):
        return
    from rey_lib.requester import AccessRefused  # noqa: PLC0415 -- logs reaches this module

    requester.record(f"connection {name}", "connect", allowed=False)
    raise AccessRefused(f"connection: '{name}' is not open to the identity that asked for it.")


def _connection_definitions(ctx: Any) -> dict[str, Any]:
    """Return the configured connection records, keyed by name.

    Discovery. A duplicate name is a configuration error rather than a silent
    last-one-wins: two records under one name is how a consumer ends up on a
    different database from the one it asked for.
    """
    records = list(getattr(ctx, "connections", None)
                   or getattr(ctx, "db_connections", None) or [])
    found: dict[str, Any] = {}
    for record in records:
        name = getattr(record, "name", None)
        if name is None and isinstance(record, dict):
            name = record.get("name")
        if not name:
            raise ConfigError("connection: a connection config must carry a name.")
        if str(name) in found:
            raise ConfigError(
                f"connections declares '{name}' more than once. A name "
                "must identify one database, or a consumer naming it cannot know "
                "which one it reached."
            )
        found[str(name)] = record
    return found


def _alias_map(ctx: Any) -> dict[str, str]:
    """Return this run's connection aliases, keyed by configured name.

    Absent or empty is the ordinary case and answers an empty mapping: a run
    that declared no alias routes exactly as the installation says.
    """
    aliases = getattr(ctx, CONNECTION_ALIASES_ATTR, None)
    if not aliases:
        return {}
    if hasattr(aliases, "items"):
        return {str(key): str(value) for key, value in aliases.items()}
    return {}


def _effective_connection_name(ctx: Any, name: str) -> str:
    """Return the connection this run actually uses for ``name``.

    One hop, never a chain. ``validate_connection_aliases`` refuses an alias
    whose target is itself aliased, so a single lookup here is the whole
    translation and there is no order-dependent second hop to reason about.

    The configured name is not altered anywhere -- ``ctx.control.connection``
    still reads what the YAML declared. Configuration says what is configured;
    this says what this run reaches.
    """
    return _alias_map(ctx).get(str(name), str(name))


def validate_connection_aliases(ctx: Any) -> None:
    """Refuse an unusable alias map before any application work starts.

    Called once as the context is built rather than at first use. An alias that
    cannot be honoured is a routing error for the whole run, and discovering it
    at the first query means discovering it after work has been done that the
    run cannot record.

    Raises
    ------
    ConfigError
        When an alias names an unconfigured connection on either side, when a
        connection is aliased to itself, or when aliases form a chain.
    """
    aliases = _alias_map(ctx)
    if not aliases:
        return

    definitions = _connection_definitions(ctx)
    known = ", ".join(sorted(definitions)) or "none"

    for configured, runtime in aliases.items():
        if configured not in definitions:
            raise ConfigError(
                f"connection alias '{configured}={runtime}': '{configured}' is not a "
                f"configured connection, so nothing resolves it. Known connections: {known}."
            )
        if runtime not in definitions:
            raise ConfigError(
                f"connection alias '{configured}={runtime}': '{runtime}' is not a "
                f"configured connection. Known connections: {known}."
            )
        if configured == runtime:
            raise ConfigError(
                f"connection alias '{configured}={runtime}' aliases a connection to "
                "itself, which states nothing. Remove it."
            )

    # A chain is refused rather than resolved one hop: which name a run reached
    # would otherwise depend on evaluation order, and a quietly unreached target
    # is exactly the silent wrong answer this mechanism must not introduce.
    for configured, runtime in sorted(aliases.items()):
        if runtime in aliases:
            raise ConfigError(
                f"connection aliases form a chain: '{configured}={runtime}' and "
                f"'{runtime}={aliases[runtime]}'. An alias is one hop -- name the "
                f"connection each configured name should reach directly."
            )


def _provider_of(record: Any) -> str:
    """The provider a connections[] record declares, whether a Namespace or a dict."""
    provider = getattr(record, "provider", None)
    if provider is None and isinstance(record, dict):
        provider = record.get("provider")
    return str(provider or "")


def is_database_connection(item: Any) -> bool:
    """Whether ``item`` is a database connection -- a built one or its record.

    The question a database-only consumer asks of the heterogeneous connection
    list (backlog 673): a list of database choices, a command that opens a
    handle. Answered beside the dispatch that builds each kind, so no consumer
    names the providers that are not databases. The registry itself still
    resolves and returns every connection.

    Args:
        item: A built connection, or a ``connections[]`` record.

    Returns:
        True for a database ``Connection`` or a record that resolves to one --
        both carry the declared ``provider``, as an ``HttpConnection`` does.
    """
    return _provider_of(item) != _HTTP_PROVIDER


def is_http_connection(item: Any) -> bool:
    """Whether ``item`` is an HTTP connection -- a built one or its record.

    POSITIVE SELECTION (backlog 668): the http provider, not "anything that is
    not a database", so a later non-database provider is never offered where an
    HTTP connection is asked for. Answered beside the dispatch, as
    :func:`is_database_connection` is.

    Args:
        item: A built connection, or a ``connections[]`` record.

    Returns:
        True for an ``HttpConnection`` or a record that resolves to one.
    """
    return _provider_of(item) == _HTTP_PROVIDER


def build_connections(ctx: Any) -> dict[str, Connection]:
    """Return one Connection per configured connection, keyed by name.

    Every one resolved through the runtime owner, so this returns the same
    objects a later ``shared_connection`` will. It no longer decides who holds
    them -- it did once, and a context holding the only copy is what scoped
    sharing to a context instead of to the runtime.

    What it still is: the eager check that a configuration is usable, which
    fails at composition rather than at the first query.

    A connection that must authenticate as the signed-in user (#1578) is not
    built for a context naming no user -- an application starting up, say: it
    is resolved later, per user, and is never opened another way. One not open to
    whoever the process works for (#3284) is not built either: asking for it is refused
    where it is asked for, and does not stop the application starting.
    """
    requester = _requester(ctx)
    identity = _database_identity(ctx)
    return {
        name: _OWNER.resolve(ctx, name)
        for name, record in _connection_definitions(ctx).items()
        if name != "bootstrap" and (identity or not _requires_signed_in_user(record))
        and _open_to(requester, record)
    }


def available_connections(ctx: Any) -> dict[str, Any]:
    """Every connection ``ctx`` may use, by name: declared and user-managed (#1605).

    What a surface lists connections from. ``build_connections`` stays what startup
    runs -- the declared connections only, before Control exists; this is the same
    owner's answer once Control is there: the declared connections, then the
    user-managed definitions this context may use (``ConnectionOwner.available``).
    Nothing is opened.
    """
    return _OWNER.available(ctx)


def requires_signed_in_user(ctx: Any, name: str) -> bool:
    """Whether the connection ``name`` must authenticate as the signed-in user (#1578).

    Read from its declaration -- this owner's rule (``SIGNED_IN_USER``) -- after the
    run's alias, exactly as ``shared_connection`` would resolve it. Nothing is
    opened or held. A name that is not configured answers False: it cannot be
    opened at all.
    """
    if not name:
        return False
    record = _connection_definitions(ctx).get(_effective_connection_name(ctx, str(name)))
    return record is not None and _requires_signed_in_user(record)


def shared_connection(
    ctx: Any, name: str, definition: Optional[dict[str, Any]] = None,
    *, role: Optional[str] = None,
) -> Connection:
    """Return the shared Connection named ``name``.

    The one lookup surface for consumers. Nothing resolves a connection config
    or opens a handle itself: naming a connection yields the object every other
    consumer of that name already holds.

    Any context that can identify the configured connection resolves to the same
    object, whether or not it went through a composition step. That is what lets
    a Console request resolve a fresh context per request and still reach the
    connection everything else is using.

    A governed HTTP job hands in its connection ``definition`` (backlog 838):
    the owner holds that HttpConnection, apart from the declared connections,
    for every job naming it.

    Raises
    ------
    ConfigError
        When no connection is configured under that name, or a governed
        definition disagrees with the one held.
    """
    return _OWNER.resolve(ctx, name, definition, **({"role": role} if role is not None else {}))
