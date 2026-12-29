"""The runtime's authentication objects, held once per declared identity (#1527).

The authentication counterpart of ``rey_lib.db.connection.ConnectionOwner``. An
installation declares its authentication objects in its configuration, as it
declares its connections::

    identity_providers:         name, connection
    identity_provider_clients:  name, provider, policy, client_id, client_secret,
                                redirect_uri, groups_claim
    authentication_policies:    name, pkce

and the Keycloak group whose members may use it, in its security block
(``security.keycloak_group``, #1557).

The installation's context is discovery: it says what is declared. This owner
turns a declared name into the object, the first time it is asked, and answers
the same object afterwards. Relationships are resolved by identity -- a client's
``provider`` and ``policy`` through this owner, a provider's ``connection``
through ``ConnectionOwner`` -- so nothing is assembled from fragments and no
attribute is defined twice.

Identity is the declaring configuration and the name within it, exactly as a
connection's is.

**It also owns authentication state and its lifecycle (#1528).** Two kinds,
both held in this process's memory and nowhere else, so a restart ends them:

- *pending logins* -- the :class:`AuthorizationRequest` a login began with,
  keyed by its ``state``, until its callback arrives. A ``state`` is taken out
  the moment a callback names it, before anything is exchanged, so a replayed
  callback is refused whether or not the first exchange succeeded. One that
  waited past its policy's ``login_timeout_seconds`` is refused.
- *authenticated sessions* -- :class:`AuthenticatedSession`, created from a
  completed login's validated claims, found by their opaque id (which also
  records their use), expired by their policy's idle and absolute lifetimes,
  and revoked on logout. An expired or revoked session is gone and cannot be
  found again.
- *token grants* (#1578) -- where a session's client declares a database scope,
  the access and refresh tokens its login was issued, held beside the session
  and never on it. :meth:`AuthenticationOwner.access_grant` answers the current
  access token, refreshing it once it is within the policy's
  ``token_refresh_seconds`` of expiry; a refresh the provider refuses ends the
  session. A grant ends with its session. What a token is used for is its
  holder's: this owner manages no database connection.

Nothing about any of them is logged.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

from rey_lib.auth.authenticated_session import AuthenticatedSession
from rey_lib.auth.authentication_policy import AuthenticationPolicy
from rey_lib.auth.identity_provider import IdentityProvider
from rey_lib.auth.identity_provider_client import (
    AuthorizationRequest, IdentityProviderClient, TokenGrant,
)
from rey_lib.auth.session_cookie import SessionCookie
from rey_lib.db.connection import _config_identity, connection_owner
from rey_lib.errors.error_utils import AuthenticationError, ConfigError
from rey_lib.logs import AppLogger
from rey_lib.secrets import SecretReference, SecretResolver

__all__ = ["AccessGrant", "AuthenticationOwner", "authentication_owner"]

_logger = AppLogger(__name__)

#: The ID-token claim naming the user's login. It identifies the person and is not a
#: database login: a signed-in connection logs in as the user's authorized database
#: role -- the access token's database_roles_claim (#1617) -- and the database decides
#: from the token whether this user may use it.
_LOGIN_CLAIM = "preferred_username"


@dataclass(frozen=True)
class AccessGrant:
    """A session's current access token, as its holder presents it (#1578).

    ``login`` is the user's login name, ``issuer`` and ``client_id`` say who issued
    the token to whom, ``expires_at`` is when it expires in seconds since the
    epoch, ``subject`` is the validated identity's stable ``sub`` -- with the
    issuer, the external identity a Rey user is found by. The token is never in
    the repr.
    """

    login: str
    issuer: str
    client_id: str
    access_token: str = field(repr=False)
    expires_at: float
    subject: str = ""
    #: The user's authorized database roles, as the access token carries them in the
    #: client's database_roles_claim (#1617); empty where none is declared or carried.
    database_roles: tuple[str, ...] = ()
    #: The Keycloak groups the session's validated ID token stated at sign-in (#3283).
    groups: tuple[str, ...] = ()

_Built = TypeVar("_Built")


def _field(record: Any, name: str) -> Any:
    """One field of a declaration, whether a Namespace or a dict."""
    if isinstance(record, dict):
        return record.get(name)
    return getattr(record, name, None)


def _declared(ctx: Any, collection: str, name: str) -> Any:
    """The one declaration named ``name`` in ``ctx.<collection>``.

    Raises:
        ConfigError: When no name is given, none is declared by that name, or the
            name is declared more than once.
    """
    if not str(name or "").strip():
        raise ConfigError(f"{collection}: no name was given.")
    records = [record for record in (getattr(ctx, collection, None) or [])
               if str(_field(record, "name") or "") == str(name)]
    if not records:
        known = sorted(str(_field(record, "name") or "")
                       for record in (getattr(ctx, collection, None) or []))
        raise ConfigError(
            f"{collection}: '{name}' is not declared. Declared: {', '.join(known) or 'none'}."
        )
    if len(records) > 1:
        raise ConfigError(f"{collection} declares '{name}' more than once.")
    return records[0]


def _database_roles(client: IdentityProviderClient, access_token: str) -> tuple[str, ...]:
    """The database roles the access token carries in the client's declared claim (#1617).

    Read from the token Keycloak just issued to this client over its own TLS
    connection; which role a session may use is still PostgreSQL's decision, whose
    validator verifies the token and this same claim. Empty where the client
    declares no claim or the token carries none.

    Raises:
        AuthenticationError: When the token cannot be read, or the claim is present
            but is not a list of role names.
    """
    if client.database_roles_claim is None:
        return ()
    from joserfc import jws  # noqa: PLC0415

    try:
        claims = json.loads(jws.extract_compact(access_token.encode("ascii")).payload)
    except (ValueError, UnicodeError) as unreadable:
        raise AuthenticationError(
            f"identity provider client '{client.name}': the access token cannot be read."
        ) from unreadable
    value = claims.get(client.database_roles_claim) if isinstance(claims, dict) else None
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(one, str) and one for one in value):
        raise AuthenticationError(
            f"identity provider client '{client.name}': the access token's "
            f"'{client.database_roles_claim}' claim is not a list of role names."
        )
    return tuple(value)


def _groups(client: IdentityProviderClient, claims: dict[str, Any]) -> tuple[str, ...]:
    """The group names a validated ID token carries in the client's declared claim.

    None where the client declares no claim or the token carries none.

    Raises:
        AuthenticationError: When the claim is present but is not a list of names.
    """
    if client.groups_claim is None or client.groups_claim not in claims:
        return ()
    value = claims[client.groups_claim]
    if not isinstance(value, list) or not all(isinstance(one, str) for one in value):
        raise AuthenticationError(
            f"identity provider client '{client.name}': the ID token's "
            f"'{client.groups_claim}' claim is not a list of group names."
        )
    return tuple(value)


class _HeldGrant:
    """One session's token grant: the client that refreshes it, and when it expires."""

    __slots__ = ("client", "login", "issuer", "subject", "grant", "expires_at", "refreshing")

    def __init__(self, client: IdentityProviderClient, login: str, issuer: str,
                 grant: TokenGrant, expires_at: float, subject: str = "") -> None:
        self.client = client
        self.login = login
        self.issuer = issuer
        # The validated identity's stable sub: with the issuer, its external identity.
        self.subject = subject
        self.grant = grant
        self.expires_at = expires_at
        # One refresh at a time per session: a refresh token is spent by its use.
        self.refreshing = threading.Lock()


class _PendingLogin:
    """One login waiting for its callback: whose it is, what it began with, and when."""

    __slots__ = ("client_key", "request", "began")

    def __init__(self, client_key: tuple[str, ...], request: AuthorizationRequest,
                 began: float) -> None:
        self.client_key = client_key
        self.request = request
        self.began = began


class AuthenticationOwner:
    """Holds one object per declared authentication identity, and authentication state.

    Args:
        clock: Where time is read from: monotonic seconds. Supplied so expiry is
            testable without waiting.
        wall_clock: Where token expiry is read from: seconds since the epoch, the
            time a token's lifetime is stated in (#1578). Supplied for tests.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time) -> None:
        """Hold nothing yet."""
        self._held: dict[tuple[str, ...], Any] = {}
        self._clock = clock
        self._wall_clock = wall_clock
        #: Each session's token grant, by session id (#1578).
        self._grants: dict[str, _HeldGrant] = {}
        self._state_guard = threading.Lock()
        self._pending: dict[str, _PendingLogin] = {}
        self._sessions: dict[str, AuthenticatedSession] = {}

    def __repr__(self) -> str:
        return f"<AuthenticationOwner {len(self._held)} held>"

    @property
    def name(self) -> str:
        """A label for runtime collection reporting."""
        return "authentication"

    def client(self, ctx: Any, name: str) -> IdentityProviderClient:
        """The identity provider client declared as ``name``."""
        return self._hold(ctx, "identity_provider_clients", name, self._build_client)

    def provider(self, ctx: Any, name: str) -> IdentityProvider:
        """The identity provider declared as ``name``."""
        return self._hold(ctx, "identity_providers", name, self._build_provider)

    def policy(self, ctx: Any, name: str) -> AuthenticationPolicy:
        """The authentication policy declared as ``name``."""
        return self._hold(ctx, "authentication_policies", name, self._build_policy)

    def _hold(self, ctx: Any, collection: str, name: str,
              build: Callable[[Any, Any], _Built]) -> _Built:
        """The held object for one declaration, built from it the first time."""
        key = (_config_identity(ctx), collection, str(name))
        held = self._held.get(key)
        if held is None:
            held = build(ctx, _declared(ctx, collection, name))
            self._held[key] = held
        return held

    def _build_policy(self, ctx: Any, record: Any) -> AuthenticationPolicy:
        """An authentication policy from its declaration."""
        return AuthenticationPolicy(
            name=_field(record, "name"), pkce=_field(record, "pkce"),
            session_idle_seconds=_field(record, "session_idle_seconds"),
            session_max_seconds=_field(record, "session_max_seconds"),
            login_timeout_seconds=_field(record, "login_timeout_seconds"),
            token_refresh_seconds=_field(record, "token_refresh_seconds"),
        )

    def _build_provider(self, ctx: Any, record: Any) -> IdentityProvider:
        """An identity provider and the governed connection it is reached through."""
        name = str(_field(record, "name") or "")
        connection_name = str(_field(record, "connection") or "")
        if not connection_name:
            raise ConfigError(f"identity provider '{name}': no connection is named.")
        return IdentityProvider(
            name=name, connection=connection_owner().resolve(ctx, connection_name),
        )

    def _build_client(self, ctx: Any, record: Any) -> IdentityProviderClient:
        """An identity provider client and the provider and policy it references."""
        name = str(_field(record, "name") or "")
        client = IdentityProviderClient(
            name=name,
            client_id=_field(record, "client_id"),
            client_secret=SecretReference.from_declaration(
                _field(record, "client_secret"), owner=f"identity provider client '{name}'",
            ),
            secrets=SecretResolver.for_context(ctx),
            provider=self.provider(ctx, _field(record, "provider")),
            policy=self.policy(ctx, _field(record, "policy")),
            redirect_uri=_field(record, "redirect_uri"),
            groups_claim=_field(record, "groups_claim"),
            post_logout_redirect_uri=_field(record, "post_logout_redirect_uri"),
            database_scope=_field(record, "database_scope"),
            database_roles_claim=_field(record, "database_roles_claim"),
        )
        if client.database_scope is not None and client.policy.token_refresh_seconds is None:
            raise ConfigError(
                f"identity provider client '{name}' declares database_scope, and its policy "
                f"'{client.policy.name}' declares no token_refresh_seconds: a database "
                "credential it cannot refresh would end mid-session."
            )
        return client

    # -- the browser-facing contract (#1529) ------------------------------------

    def browser_session_cookie(self, ctx: Any, client_name: str, origin: str) -> SessionCookie:
        """Validate what a browser-facing server authenticates through; answer its cookie.

        Authentication is a required deployment contract: a browser-facing server
        starts only with a named, valid client. This is the whole validation, so
        the server that calls it interprets none of it:

        - a client is named -- nothing is selected or created when none is;
        - it, its provider, its policy and its secret declaration resolve;
        - the browser-facing ``origin`` is one the cookie policy accepts;
        - the client declares a redirect URI, on that origin.

        Raises:
            ConfigError: When any of those fails.
        """
        name = str(client_name or "").strip()
        if not name:
            raise ConfigError(
                "No identity provider client is named for this browser-facing server; it "
                "does not start without a governed authentication configuration."
            )
        client = self.client(ctx, name)
        cookie = SessionCookie(origin)
        if client.redirect_uri is None:
            raise ConfigError(
                f"identity provider client '{client.name}' declares no redirect_uri; the "
                "browser-facing server does not start without its exact callback."
            )
        cookie.require_on_origin(client.redirect_uri)
        return cookie

    # -- logins ---------------------------------------------------------------

    def begin_login(self, ctx: Any, client_name: str) -> str:
        """Begin one login through the named client; answer where the browser is sent.

        The request's state, nonce and PKCE verifier are the client's to make;
        this holds the request until its callback, and nothing else sees it.

        Raises:
            ConfigError: When the client is not declared or has no redirect URI.
            AuthenticationError: When the provider cannot satisfy the policy.
        """
        client = self.client(ctx, client_name)
        request = client.authorization_request()
        key = self._client_key(ctx, client_name)
        with self._state_guard:
            now = self._clock()
            self._sweep(now)
            self._pending[request.state] = _PendingLogin(key, request, now)
        return request.url

    def complete_login(self, ctx: Any, client_name: str, state: str,
                       code: str) -> AuthenticatedSession:
        """Complete the login a callback answers; answer the session it creates.

        The state is taken out before anything else happens, so it is good for
        one callback only. It must be one this owner began for this client,
        within the policy's login timeout. The code is then exchanged and the ID
        token validated by the client; only validated claims make a session.

        Raises:
            AuthenticationError: When the state is unknown, already used, timed
                out or another client's, or the exchange or ID token is refused.
            ConfigError: When the client is not declared.
        """
        client = self.client(ctx, client_name)
        key = self._client_key(ctx, client_name)
        with self._state_guard:
            now = self._clock()
            pending = self._pending.pop(str(state or ""), None)
            self._sweep(now)
        if pending is None or pending.client_key != key:
            raise AuthenticationError(
                "The login callback names no login this server began, or one already used."
            )
        if now - pending.began >= client.policy.login_timeout_seconds:
            raise AuthenticationError("The login waited too long for its callback; begin again.")
        login = client.exchange_code(pending.request, code)
        claims = login.claims
        held = self._held_grant(client, claims, login.grant)
        session = AuthenticatedSession(
            client=client.name, provider=client.provider.name,
            issuer=str(claims["iss"]), subject=str(claims["sub"]),
            policy=client.policy, now=self._clock(),
            groups=_groups(client, claims),
            id_token=login.id_token,
            # The name the signed-in user is shown by (#1632), from the same validated
            # claims: no further provider request.
            login=str(claims.get(_LOGIN_CLAIM) or ""),
        )
        with self._state_guard:
            self._sessions[session.id] = session
            if held is not None:
                self._grants[session.id] = held
        _logger.info("identity provider %s: signed in subject=%s issuer=%s client=%s",
                     session.provider, session.subject, session.issuer, session.client)
        return session

    def _held_grant(self, client: IdentityProviderClient, claims: dict[str, Any],
                    grant: TokenGrant | None) -> _HeldGrant | None:
        """The grant a login's session holds; None where its client declares no database scope.

        Raises:
            AuthenticationError: When the client declares one and the login was
                issued no access token.
        """
        if client.database_scope is None:
            return None
        login = str(claims.get(_LOGIN_CLAIM) or "")
        if grant is None:
            raise AuthenticationError(
                f"identity provider client '{client.name}': the sign-in was issued no access "
                "token."
            )
        return _HeldGrant(client, login, str(claims["iss"]), grant,
                          self._wall_clock() + grant.expires_in, str(claims["sub"]))

    def access_grant(self, session: AuthenticatedSession) -> AccessGrant | None:
        """The session's current access token, refreshed first when it is near expiry (#1578).

        Refreshed once it is within the policy's ``token_refresh_seconds`` of
        expiry. None where the session holds no grant -- its client declares no
        database scope.

        Raises:
            AuthenticationError: When the session is no longer live, or the
                provider refuses the refresh -- the session is ended then.
        """
        with self._state_guard:
            live = session.id in self._sessions
            held = self._grants.get(session.id)
        if not live:
            raise AuthenticationError("No authenticated session is open for this browser.")
        if held is None:
            return None
        with held.refreshing:
            margin = held.client.policy.token_refresh_seconds or 0
            if held.expires_at - self._wall_clock() <= margin:
                try:
                    held.grant = held.client.refresh(held.grant.refresh_token)
                except AuthenticationError:
                    self.revoke_session(session.id)
                    _logger.info(
                        "identity provider %s: session revoked, the sign-in could not be "
                        "renewed subject=%s issuer=%s client=%s",
                        session.provider, session.subject, session.issuer, session.client)
                    raise AuthenticationError(
                        "The sign-in could not be renewed; sign in again.") from None
                held.expires_at = self._wall_clock() + held.grant.expires_in
            return AccessGrant(login=held.login, issuer=held.issuer,
                               client_id=held.client.client_id,
                               access_token=held.grant.access_token,
                               expires_at=held.expires_at, subject=held.subject,
                               database_roles=_database_roles(held.client,
                                                              held.grant.access_token),
                               groups=tuple(session.groups))

    # -- sessions -------------------------------------------------------------

    def validate_session(self, session_id: str) -> AuthenticatedSession:
        """The live session with that id, its use recorded; or a refusal.

        A session past either lifetime is removed here and refused; it cannot
        be found again.

        Raises:
            AuthenticationError: When no live session has that id.
        """
        with self._state_guard:
            now = self._clock()
            self._sweep(now)
            session = self._sessions.get(str(session_id or ""))
            if session is None:
                raise AuthenticationError("No authenticated session is open for this browser.")
            session.touch(now)
            return session

    def may_open(self, session: AuthenticatedSession | None, ctx: Any) -> bool:
        """Whether ``session`` may use the installation ``ctx`` is the context of (#1557).

        Its user may when the provider stated, at sign-in, membership of the
        Keycloak group the installation declares in ``security.keycloak_group``.
        No session is no membership.

        Raises:
            ConfigError: When the installation declares no Keycloak group: an
                installation nobody is said to belong to is a configuration
                failure, never an open door and never a denial.
        """
        group = str(_field(getattr(ctx, "security", None), "keycloak_group") or "").strip()
        if not group:
            installation = getattr(getattr(ctx, "installation", None), "name", "") or "?"
            raise ConfigError(
                f"installation '{installation}': security.keycloak_group is not declared, "
                "so no one can be admitted to it."
            )
        return session is not None and session.is_member_of(group)

    def revoke_session(self, session_id: str) -> AuthenticatedSession | None:
        """End one session now; answer it. Revoking one that is already gone does nothing."""
        with self._state_guard:
            self._grants.pop(str(session_id or ""), None)
            return self._sessions.pop(str(session_id or ""), None)

    def end_session_url(self, ctx: Any, client_name: str,
                        session: AuthenticatedSession | None = None) -> str:
        """Where a browser ends its provider session after this owner revoked Rey's (#1572).

        Revoking the Rey session leaves the provider's: without ending it there, the
        next sign-in at the same browser completes silently as the same person.
        """
        return self.client(ctx, client_name).end_session_url(
            session.id_token if session is not None else None)

    def _sweep(self, now: float) -> None:
        """Drop expired sessions and timed-out logins. Called under the state guard."""
        for sid in [sid for sid, one in self._sessions.items() if one.expired(now)]:
            ended = self._sessions.pop(sid)
            self._grants.pop(sid, None)
            _logger.info("identity provider %s: session expired subject=%s issuer=%s client=%s",
                         ended.provider, ended.subject, ended.issuer, ended.client)
        stale = [state for state, one in self._pending.items()
                 if now - one.began >= self._login_timeout(one.client_key)]
        for state in stale:
            del self._pending[state]

    def _login_timeout(self, client_key: tuple[str, ...]) -> float:
        """The login timeout of the client a pending login belongs to."""
        held = self._held.get(client_key)
        return held.policy.login_timeout_seconds if held is not None else 0.0

    @staticmethod
    def _client_key(ctx: Any, client_name: str) -> tuple[str, ...]:
        """The identity of one declared client, as it is held."""
        return (_config_identity(ctx), "identity_provider_clients", str(client_name))

    def close(self) -> None:
        """Hold nothing: no objects, no pending logins, no sessions.

        Connections are closed by their own owner.
        """
        self._held = {}
        with self._state_guard:
            self._pending.clear()
            self._sessions.clear()
            self._grants.clear()


_OWNER = AuthenticationOwner()


def authentication_owner() -> AuthenticationOwner:
    """Return the runtime's authentication owner."""
    return _OWNER
