"""A client registered with an identity provider (#1527).

An ``IdentityProviderClient`` owns one registration: its ``client_id``, its
credential (a :class:`SecretReference`), its exact ``redirect_uri``, and the
provider and policy it is held to. It owns the two protocol steps a relying
party performs:

    authorization_request()   nonce, state and PKCE verifier generated here;
                              the request URL built for the provider's
                              authorization endpoint
    exchange_code(request, code)
                              the code exchanged at the token endpoint with
                              client authentication and the request's PKCE
                              verifier; the ID token validated by the provider
                              against the request's nonce
    client_credentials()      an access token for the client itself (#1617),
                              requested with its own credential and its
                              database scope; no user takes part

It owns no browser interaction and no transaction storage. The authentication
owner (:class:`rey_lib.auth.owner.AuthenticationOwner`) holds the returned
:class:`AuthorizationRequest` until the callback arrives, correlates them by
``state``, and hands both back here (#1528).

There is no provider-specific branch: Rey Auth and every external provider are
reached through the same methods.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlencode

from authlib.common.security import generate_token
from authlib.oauth2.auth import ClientAuth
from authlib.oauth2.rfc6749.parameters import prepare_grant_uri, prepare_token_request

from rey_lib.auth.authentication_policy import AuthenticationPolicy
from rey_lib.auth.identity_provider import IdentityProvider
from rey_lib.errors.error_utils import AuthenticationError, ConfigError
from rey_lib.secrets import SecretReference, SecretResolver

__all__ = ["AuthorizationRequest", "IdentityProviderClient", "TokenGrant", "ValidatedLogin"]

#: The scope OpenID Connect requires on every authentication request.
_OPENID_SCOPE = "openid"

#: Lengths of the generated values. RFC 7636 requires a 43-128 character
#: verifier; state and nonce are unguessable correlation values.
_VERIFIER_LENGTH = 64
_CORRELATION_LENGTH = 32


@dataclass(frozen=True)
class AuthorizationRequest:
    """One authorization request, as the browser driver must hold it until the callback.

    ``url`` is where the browser is sent; it carries the nonce and the PKCE
    challenge, as the protocol requires. ``state`` correlates the callback with
    this request. ``code_verifier`` is this request's secret and never leaves the
    server; it and the nonce are handed back to :meth:`exchange_code`. Only
    ``state`` appears in the repr, so logging the request exposes neither.
    """

    url: str = field(repr=False)
    state: str
    nonce: str = field(repr=False)
    code_verifier: str = field(repr=False)


@dataclass(frozen=True)
class TokenGrant:
    """The access token a token endpoint issued, the refresh token beside it, and its life (#1578).

    Neither token is in the repr, so logging a grant exposes nothing.
    ``expires_in`` is the access token's lifetime in seconds, as the endpoint stated it.
    """

    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_in: int


@dataclass(frozen=True)
class ValidatedLogin:
    """What a completed code exchange answers: the validated claims, the ID token, the grant.

    The ID token is kept only so the session can end the provider's session in one
    step (``id_token_hint``, #1572). It is never in the repr, so logging this exposes
    nothing. ``grant`` is the access and refresh tokens the exchange issued (#1578),
    None where the endpoint issued no access token.
    """

    claims: dict[str, object]
    id_token: str = field(repr=False)
    grant: TokenGrant | None = field(default=None, repr=False)


class IdentityProviderClient:
    """One client registration with an identity provider.

    Args:
        name: The client declaration's identity.
        client_id: The client identifier registered with the provider.
        client_secret: The client's credential, by reference.
        secrets: The shared resolver the reference is resolved through, at the
            moment the code is exchanged and not before.
        provider: The provider this client is registered with.
        policy: The authentication requirements this client is held to.
        redirect_uri: The exact registered callback URI, or None until one is
            registered. No wildcard is accepted.
        post_logout_redirect_uri: Where the provider returns the browser after it ends
            its session (#1572), exact and registered with the provider; None
            leaves the provider on its own page.
        groups_claim: The ID-token claim the provider carries the user's group
            names in (#1557), or None where the client declares none -- then a
            session made through it belongs to no group.
        database_scope: The scope whose access token a database accepts as the
            signed-in user's login (#1578), requested at sign-in; None where the
            client declares none -- then a session made through it has no database
            credential.
        database_roles_claim: The access-token claim the provider carries the user's
            authorized database roles in (#1617) -- the role a signed-in database
            connection logs in as; None where the client declares none.

    Raises:
        ConfigError: When the name or client_id is blank, or the redirect URI is
            a pattern rather than one exact URI.
    """

    def __init__(
        self,
        *,
        name: str,
        client_id: str,
        client_secret: SecretReference,
        secrets: SecretResolver,
        provider: IdentityProvider,
        policy: AuthenticationPolicy,
        redirect_uri: str | None = None,
        groups_claim: str | None = None,
        post_logout_redirect_uri: str | None = None,
        database_scope: str | None = None,
        database_roles_claim: str | None = None,
    ) -> None:
        self._name = str(name or "").strip()
        if not self._name:
            raise ConfigError("An identity provider client is declared without a name.")
        self._client_id = str(client_id or "").strip()
        if not self._client_id:
            raise ConfigError(f"identity provider client '{self._name}': client_id is blank.")
        uri = str(redirect_uri or "").strip() or None
        if uri is not None and "*" in uri:
            raise ConfigError(
                f"identity provider client '{self._name}': redirect_uri must be one exact "
                "URI, never a pattern."
            )
        secrets.require_declared(client_secret)
        self._secret = client_secret
        self._secrets = secrets
        self._provider = provider
        self._policy = policy
        self._redirect_uri = uri
        self._groups_claim = str(groups_claim or "").strip() or None
        self._database_scope = str(database_scope or "").strip() or None
        self._database_roles_claim = str(database_roles_claim or "").strip() or None
        after = str(post_logout_redirect_uri or "").strip() or None
        if after is not None and "*" in after:
            raise ConfigError(
                f"identity provider client '{self._name}': post_logout_redirect_uri must be"
                " one exact URI, never a pattern."
            )
        self._post_logout_redirect_uri = after

    def __repr__(self) -> str:
        return (f"<IdentityProviderClient {self._name} client_id={self._client_id}"
                f" provider={self._provider.name} policy={self._policy.name}>")

    # -- identity and relationships -----------------------------------------

    @property
    def name(self) -> str:
        """The client declaration's identity."""
        return self._name

    @property
    def client_id(self) -> str:
        """The client identifier registered with the provider."""
        return self._client_id

    @property
    def client_secret(self) -> SecretReference:
        """The client's credential, by reference. Never its value."""
        return self._secret

    @property
    def provider(self) -> IdentityProvider:
        """The provider this client is registered with."""
        return self._provider

    @property
    def policy(self) -> AuthenticationPolicy:
        """The authentication requirements this client is held to."""
        return self._policy

    @property
    def redirect_uri(self) -> str | None:
        """The exact registered callback URI; None until one is registered."""
        return self._redirect_uri

    @property
    def groups_claim(self) -> str | None:
        """The ID-token claim carrying the user's group names; None where none is declared."""
        return self._groups_claim

    @property
    def database_scope(self) -> str | None:
        """The scope requested so the access token is a database login (#1578); None for none."""
        return self._database_scope

    @property
    def database_roles_claim(self) -> str | None:
        """The access-token claim carrying the user's authorized database roles (#1617)."""
        return self._database_roles_claim

    # -- protocol -----------------------------------------------------------

    def authorization_request(self) -> AuthorizationRequest:
        """A new authorization request: nonce, state and PKCE verifier generated here.

        Raises:
            ConfigError: When no redirect URI is registered yet.
            AuthenticationError: When the provider does not support the policy's
                PKCE method.
        """
        redirect_uri = self._require_redirect_uri()
        if not self._provider.supports_pkce(self._policy.pkce_method):
            raise AuthenticationError(
                f"identity provider client '{self._name}': provider "
                f"'{self._provider.name}' does not declare PKCE {self._policy.pkce_method}."
            )
        verifier = generate_token(_VERIFIER_LENGTH)
        state = generate_token(_CORRELATION_LENGTH)
        nonce = generate_token(_CORRELATION_LENGTH)
        url = prepare_grant_uri(
            self._provider.endpoint("authorization_endpoint"),
            self._client_id,
            "code",
            redirect_uri=redirect_uri,
            scope=(f"{_OPENID_SCOPE} {self._database_scope}" if self._database_scope
                   else _OPENID_SCOPE),
            state=state,
            nonce=nonce,
            code_challenge=self._policy.pkce_challenge(verifier),
            code_challenge_method=self._policy.pkce_method,
        )
        return AuthorizationRequest(url=url, state=state, nonce=nonce, code_verifier=verifier)

    def end_session_url(self, id_token_hint: str | None = None) -> str:
        """Where a browser ends its session with the provider (OpenID Connect RP-initiated logout).

        The provider's own end_session_endpoint, from its validated discovery
        document, naming this client. With the session's ID token as
        ``id_token_hint`` and this client's registered post-logout redirect, the
        provider ends its session without asking and returns the browser (#1572);
        without them it confirms the logout on its own page.

        Raises:
            AuthenticationError: When the provider's discovery names no end_session_endpoint.
        """
        query: dict[str, str] = {"client_id": self._client_id}
        if id_token_hint:
            query["id_token_hint"] = id_token_hint
        if self._post_logout_redirect_uri is not None:
            query["post_logout_redirect_uri"] = self._post_logout_redirect_uri
        return f"{self._provider.endpoint('end_session_endpoint')}?{urlencode(query)}"

    def exchange_code(self, request: AuthorizationRequest, code: str) -> ValidatedLogin:
        """Exchange a callback's code for the validated ID-token claims, and the ID token.

        The caller has already matched the callback to ``request`` by ``state``.
        The code is exchanged with this client's credential and ``request``'s
        PKCE verifier; the provider validates the ID token against ``request``'s
        nonce.

        Raises:
            ConfigError: When no redirect URI is registered, or the credential's
                variable is unset.
            AuthenticationError: When the code is blank, the exchange is refused,
                the answer carries no ID token, or the ID token fails validation.
        """
        redirect_uri = self._require_redirect_uri()
        if not str(code or "").strip():
            raise AuthenticationError(
                f"identity provider client '{self._name}': the callback carried no code."
            )
        body = prepare_token_request(
            "authorization_code", code=code, redirect_uri=redirect_uri,
            code_verifier=request.code_verifier,
        )
        token_endpoint = self._provider.endpoint("token_endpoint")
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        _uri, headers, body = ClientAuth(
            self._client_id, self._secrets.resolve(self._secret), "client_secret_basic",
        ).prepare("POST", token_endpoint, headers, body)
        tokens = self._provider.request_tokens(headers, body)
        id_token = str(tokens.get("id_token") or "")
        if not id_token:
            raise AuthenticationError(
                f"identity provider client '{self._name}': the token response carried no "
                "ID token."
            )
        claims = self._provider.validate_id_token(
            id_token, client_id=self._client_id, nonce=request.nonce,
        )
        # The tokens are kept only where the client asked for a database login; a
        # client that declares none keeps nothing beyond the ID token, as before.
        grant = self._grant(tokens) if self._database_scope is not None else None
        return ValidatedLogin(claims=claims, id_token=id_token, grant=grant)

    def refresh(self, refresh_token: str) -> TokenGrant:
        """A new access token for a session's refresh token, with this client's credential (#1578).

        Raises:
            AuthenticationError: When no refresh token is given, the provider refuses
                the refresh, or answers no access token.
            ConfigError: When the credential's variable is unset.
        """
        if not str(refresh_token or "").strip():
            raise AuthenticationError(
                f"identity provider client '{self._name}': there is no refresh token to refresh with."
            )
        body = prepare_token_request("refresh_token", refresh_token=refresh_token)
        token_endpoint = self._provider.endpoint("token_endpoint")
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        _uri, headers, body = ClientAuth(
            self._client_id, self._secrets.resolve(self._secret), "client_secret_basic",
        ).prepare("POST", token_endpoint, headers, body)
        grant = self._grant(self._provider.request_tokens(headers, body), refresh_token)
        if grant is None:
            raise AuthenticationError(
                f"identity provider client '{self._name}': the refresh answered no access token."
            )
        return grant

    def client_credentials(self) -> TokenGrant:
        """An access token for this client itself: the client credentials grant (#1617).

        RFC 6749 section 4.4: the client authenticates with its own credential and
        no user takes part. The client's database scope is requested where it
        declares one. No refresh token is issued; a new grant is requested whenever
        a token is needed.

        Raises:
            AuthenticationError: When the provider refuses the grant or answers no
                access token.
            ConfigError: When the credential's variable is unset.
        """
        body = prepare_token_request("client_credentials", scope=self._database_scope)
        token_endpoint = self._provider.endpoint("token_endpoint")
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        _uri, headers, body = ClientAuth(
            self._client_id, self._secrets.resolve(self._secret), "client_secret_basic",
        ).prepare("POST", token_endpoint, headers, body)
        grant = self._grant(self._provider.request_tokens(headers, body))
        if grant is None:
            raise AuthenticationError(
                f"identity provider client '{self._name}': the client credentials grant "
                "answered no access token."
            )
        return grant

    def _grant(self, tokens: dict[str, object], refresh_token: str = "") -> TokenGrant | None:
        """The access token, refresh token and lifetime a token response carries; None for none.

        A response that rotates the refresh token carries the new one; one that does
        not keeps ``refresh_token``.

        Raises:
            AuthenticationError: When an access token comes without a usable lifetime.
        """
        access = str(tokens.get("access_token") or "")
        if not access:
            return None
        lifetime = tokens.get("expires_in")
        if isinstance(lifetime, bool) or not isinstance(lifetime, int) or lifetime <= 0:
            raise AuthenticationError(
                f"identity provider client '{self._name}': the access token came without a "
                "positive expires_in."
            )
        return TokenGrant(access_token=access,
                          refresh_token=str(tokens.get("refresh_token") or refresh_token),
                          expires_in=lifetime)

    def _require_redirect_uri(self) -> str:
        """The registered redirect URI, or a refusal naming that none is registered."""
        if self._redirect_uri is None:
            raise ConfigError(
                f"identity provider client '{self._name}': no redirect_uri is registered; "
                "the exact callback URI must be registered before authenticating."
            )
        return self._redirect_uri
