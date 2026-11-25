"""The authentication objects (#1527): ownership, references and OIDC protocol behaviour.

Synthetic only; nothing reaches the network. The provider is answered through
``HttpConnection``'s public ``transport=`` boundary, so every request these
objects make is seen here -- which is also the proof that they make none any
other way.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.parse
from types import SimpleNamespace
from typing import Any, Callable

import httpx
import pytest
from corehttp.transport.httpx import HttpXTransport
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey

from rey_lib.auth import (
    AuthenticationOwner,
    AuthenticationPolicy,
    IdentityProvider,
    IdentityProviderClient,
    SessionCookie,
)
from rey_lib.auth import owner as owner_module
from rey_lib.errors.error_utils import AuthenticationError, ConfigError
from rey_lib.secrets import SecretReference, SecretResolver
from rey_lib.web_utils import HttpConnection

ISSUER = "https://idp.example.test/realms/rey"
CLIENT_ID = "rey_bff"
REDIRECT_URI = "https://console.example.test/auth/callback"
SECRET = "synthetic-client-secret"
#: The approved policy lifetimes (#1528 ruling), as a declaration carries them.
LIFETIMES = {"session_idle_seconds": 28800, "session_max_seconds": 43200,
             "login_timeout_seconds": 300}

Handler = Callable[[httpx.Request], httpx.Response]


def _discovery(**overrides: Any) -> dict[str, Any]:
    """A provider metadata document for ISSUER."""
    document = {
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/protocol/openid-connect/auth",
        "token_endpoint": f"{ISSUER}/protocol/openid-connect/token",
        "end_session_endpoint": f"{ISSUER}/protocol/openid-connect/logout",
        "jwks_uri": f"{ISSUER}/protocol/openid-connect/certs",
        "response_types_supported": ["code"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": ["RS256", "none"],
        "code_challenge_methods_supported": ["plain", "S256"],
    }
    document.update(overrides)
    return document


class Provider:
    """A synthetic provider: discovery, signing keys, a token endpoint, and what was asked."""

    def __init__(self) -> None:
        self.key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
        self.discovery = _discovery()
        self.requests: list[httpx.Request] = []
        self.id_token = ""
        self.token_status = 200

    def sign(self, **overrides: Any) -> str:
        """An ID token for CLIENT_ID, signed with the provider's key."""
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": ISSUER, "sub": "user-1", "aud": CLIENT_ID,
            "iat": now, "exp": now + 300, "nonce": "",
        }
        claims.update(overrides)
        return jwt.encode({"alg": "RS256", "kid": self.key.kid}, claims, self.key)

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json=self.discovery)
        if path.endswith("/certs"):
            return httpx.Response(200, json=KeySet([self.key]).as_dict(private=False))
        if path.endswith("/token"):
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "a", "token_type": "Bearer",
                                             "id_token": self.id_token})
        return httpx.Response(404)


def _connection(provider: Provider, base_url: str = ISSUER) -> HttpConnection:
    """The provider's governed connection, answered by ``provider``."""
    record = SimpleNamespace(name="idp", provider="http", base_url=base_url, timeout_seconds=5)
    return HttpConnection(record, ctx=None, transport=HttpXTransport(
        client=httpx.Client(transport=httpx.MockTransport(provider.answer))))


def _ctx(**extra: Any) -> SimpleNamespace:
    """An installation context declaring the client secret's variable."""
    fields: dict[str, Any] = {
        "config_path": "/installations/test/auth.yaml",
        "env": [SimpleNamespace(name="REY_BFF_OIDC_CLIENT_SECRET",
                                env_var="REY_BFF_OIDC_CLIENT_SECRET")],
    }
    fields.update(extra)
    return SimpleNamespace(**fields)


def _client(provider: Provider, redirect_uri: str | None = REDIRECT_URI,
            post_logout_redirect_uri: str | None = None) -> IdentityProviderClient:
    return IdentityProviderClient(
        name="rey_bff", client_id=CLIENT_ID,
        client_secret=SecretReference.from_declaration(
            "env.REY_BFF_OIDC_CLIENT_SECRET", owner="test"),
        secrets=SecretResolver.for_context(_ctx()),
        provider=IdentityProvider(name="dev", connection=_connection(provider)),
        policy=AuthenticationPolicy(name="pkce_s256", pkce="S256", **LIFETIMES),
        redirect_uri=redirect_uri,
        post_logout_redirect_uri=post_logout_redirect_uri,
    )


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REY_BFF_OIDC_CLIENT_SECRET", SECRET)


# -- The client's secret, through the shared contract (#1532) -------------------


class TestTheClientSecret:
    def test_an_undeclared_reference_is_refused_when_the_client_is_built(self) -> None:
        with pytest.raises(ConfigError, match="not declared"):
            IdentityProviderClient(
                name="rey_bff", client_id=CLIENT_ID,
                client_secret=SecretReference.from_declaration("env.UNDECLARED", owner="t"),
                secrets=SecretResolver.for_context(_ctx()),
                provider=IdentityProvider(name="dev", connection=_connection(Provider())),
                policy=AuthenticationPolicy(name="pkce_s256", pkce="S256", **LIFETIMES),
            )

    def test_the_client_holds_the_reference_never_the_value(self) -> None:
        client = _client(Provider())

        assert client.client_secret.describe() == "env:REY_BFF_OIDC_CLIENT_SECRET"
        assert SECRET not in repr(client)

    def test_an_unset_secret_fails_the_exchange_without_fallback(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        synthetic = Provider()
        client = _client(synthetic)
        request = client.authorization_request()
        monkeypatch.delenv("REY_BFF_OIDC_CLIENT_SECRET")

        with pytest.raises(ConfigError, match="is not set"):
            client.exchange_code(request, "code-1")

        assert not [r for r in synthetic.requests if r.url.path.endswith("/token")]


# -- AuthenticationPolicy ------------------------------------------------------


class TestAuthenticationPolicy:
    @pytest.mark.parametrize("pkce", ["plain", "", None])
    def test_only_s256_is_accepted(self, pkce: Any) -> None:
        with pytest.raises(ConfigError, match="S256"):
            AuthenticationPolicy(name="p", pkce=pkce, **LIFETIMES)

    def test_the_challenge_is_s256(self) -> None:
        verifier = "a" * 64
        challenge = AuthenticationPolicy(name="p", pkce="S256", **LIFETIMES).pkce_challenge(
            verifier)

        import hashlib  # noqa: PLC0415 -- the expected value only
        expected = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        assert challenge == expected


# -- IdentityProvider ----------------------------------------------------------


class TestDiscovery:
    def test_the_issuer_is_the_connections_base_url(self) -> None:
        provider = IdentityProvider(name="dev", connection=_connection(Provider()))

        assert provider.issuer == ISSUER

    def test_discovery_is_read_once_through_the_connection(self) -> None:
        synthetic = Provider()
        provider = IdentityProvider(name="dev", connection=_connection(synthetic))

        provider.metadata()
        provider.metadata()

        assert [str(r.url) for r in synthetic.requests] == [
            f"{ISSUER}/.well-known/openid-configuration"]

    def test_another_issuer_is_refused(self) -> None:
        synthetic = Provider()
        synthetic.discovery = _discovery(issuer="https://other.example.test/realms/rey")

        with pytest.raises(AuthenticationError, match="issuer"):
            IdentityProvider(name="dev", connection=_connection(synthetic)).metadata()

    def test_an_endpoint_on_another_origin_is_refused(self) -> None:
        synthetic = Provider()
        synthetic.discovery = _discovery(token_endpoint="https://evil.example.test/token")

        with pytest.raises(AuthenticationError, match="token_endpoint"):
            IdentityProvider(name="dev", connection=_connection(synthetic)).metadata()

    def test_a_non_http_connection_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="http connection"):
            IdentityProvider(name="dev", connection=object())  # type: ignore[arg-type]


class TestIdTokenValidation:
    def _provider(self) -> tuple[Provider, IdentityProvider]:
        synthetic = Provider()
        return synthetic, IdentityProvider(name="dev", connection=_connection(synthetic))

    def test_a_valid_token_answers_its_claims(self) -> None:
        synthetic, provider = self._provider()

        claims = provider.validate_id_token(
            synthetic.sign(nonce="n1"), client_id=CLIENT_ID, nonce="n1")

        assert claims["sub"] == "user-1"

    @pytest.mark.parametrize("overrides", [
        {"nonce": "other"},
        {"aud": "another_client"},
        {"iss": "https://other.example.test/realms/rey"},
        {"exp": int(time.time()) - 60},
    ], ids=["nonce", "audience", "issuer", "expired"])
    def test_a_failing_claim_is_refused(self, overrides: dict[str, Any]) -> None:
        synthetic, provider = self._provider()
        token = synthetic.sign(**{"nonce": "n1", **overrides})

        with pytest.raises(AuthenticationError, match="failed validation"):
            provider.validate_id_token(token, client_id=CLIENT_ID, nonce="n1")

    def test_a_missing_nonce_is_refused(self) -> None:
        synthetic, provider = self._provider()
        token = jwt.encode({"alg": "RS256", "kid": "k1"}, {
            "iss": ISSUER, "sub": "u", "aud": CLIENT_ID,
            "iat": int(time.time()), "exp": int(time.time()) + 300,
        }, synthetic.key)

        with pytest.raises(AuthenticationError, match="failed validation"):
            provider.validate_id_token(token, client_id=CLIENT_ID, nonce="n1")

    def test_validation_without_a_nonce_is_not_possible(self) -> None:
        synthetic, provider = self._provider()

        with pytest.raises(AuthenticationError, match="nonce"):
            provider.validate_id_token(synthetic.sign(), client_id=CLIENT_ID, nonce="")

    def test_a_token_from_another_key_is_refused(self) -> None:
        synthetic, provider = self._provider()
        stranger = RSAKey.generate_key(2048, parameters={"kid": "k1"})
        token = jwt.encode({"alg": "RS256", "kid": "k1"}, {
            "iss": ISSUER, "sub": "u", "aud": CLIENT_ID, "nonce": "n1",
            "iat": int(time.time()), "exp": int(time.time()) + 300,
        }, stranger)

        with pytest.raises(AuthenticationError, match="failed validation"):
            provider.validate_id_token(token, client_id=CLIENT_ID, nonce="n1")

    def test_an_unsigned_token_is_refused(self) -> None:
        _synthetic, provider = self._provider()
        header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
        payload = base64.urlsafe_b64encode(
            f'{{"iss":"{ISSUER}","aud":"{CLIENT_ID}","nonce":"n1"}}'.encode()
        ).rstrip(b"=").decode()

        with pytest.raises(AuthenticationError):
            provider.validate_id_token(f"{header}.{payload}.", client_id=CLIENT_ID, nonce="n1")

    def test_a_rotated_key_is_fetched_again_once(self) -> None:
        synthetic, provider = self._provider()
        provider.validate_id_token(synthetic.sign(nonce="n1"), client_id=CLIENT_ID, nonce="n1")
        synthetic.key = RSAKey.generate_key(2048, parameters={"kid": "k2"})

        provider.validate_id_token(synthetic.sign(nonce="n2"), client_id=CLIENT_ID, nonce="n2")

        certs = [r for r in synthetic.requests if r.url.path.endswith("/certs")]
        assert len(certs) == 2


# -- IdentityProviderClient ------------------------------------------------------


class TestAuthorizationRequest:
    def test_no_request_before_a_redirect_uri_is_registered(self) -> None:
        with pytest.raises(ConfigError, match="redirect_uri"):
            _client(Provider(), redirect_uri=None).authorization_request()

    def test_a_wildcard_redirect_uri_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="exact"):
            _client(Provider(), redirect_uri="https://console.example.test/*")

    def test_the_request_carries_pkce_s256_state_and_nonce(self) -> None:
        synthetic = Provider()
        client = _client(synthetic)

        request = client.authorization_request()
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request.url).query))

        assert request.url.startswith(synthetic.discovery["authorization_endpoint"] + "?")
        assert query["response_type"] == "code"
        assert query["client_id"] == CLIENT_ID
        assert query["redirect_uri"] == REDIRECT_URI
        assert query["scope"] == "openid"
        assert query["state"] == request.state
        assert query["nonce"] == request.nonce
        assert query["code_challenge_method"] == "S256"
        assert query["code_challenge"] == client.policy.pkce_challenge(request.code_verifier)
        assert request.code_verifier not in request.url
        assert SECRET not in request.url
        assert 43 <= len(request.code_verifier) <= 128

    def test_each_request_is_new(self) -> None:
        client = _client(Provider())

        first, second = client.authorization_request(), client.authorization_request()

        assert len({first.state, second.state, first.nonce, second.nonce,
                    first.code_verifier, second.code_verifier}) == 6

    def test_its_secrets_are_not_in_its_repr(self) -> None:
        request = _client(Provider()).authorization_request()

        assert request.nonce not in repr(request)
        assert request.code_verifier not in repr(request)
        assert request.state in repr(request)

    def test_a_provider_without_s256_is_refused(self) -> None:
        synthetic = Provider()
        synthetic.discovery = _discovery(code_challenge_methods_supported=["plain"])

        with pytest.raises(AuthenticationError, match="S256"):
            _client(synthetic).authorization_request()


class TestCodeExchange:
    def test_the_code_is_exchanged_and_the_id_token_validated(self) -> None:
        synthetic = Provider()
        client = _client(synthetic)
        request = client.authorization_request()
        synthetic.id_token = synthetic.sign(nonce=request.nonce)

        login = client.exchange_code(request, "code-1")

        assert login.claims["sub"] == "user-1"
        # Kept for the provider's logout hint (#1572), never in the repr.
        assert login.id_token == synthetic.id_token
        assert synthetic.id_token not in repr(login)
        token_call = [r for r in synthetic.requests if r.url.path.endswith("/token")][0]
        body = dict(urllib.parse.parse_qsl(token_call.content.decode()))
        assert body == {"grant_type": "authorization_code", "code": "code-1",
                        "redirect_uri": REDIRECT_URI, "code_verifier": request.code_verifier}
        basic = base64.b64encode(f"{CLIENT_ID}:{SECRET}".encode()).decode()
        assert token_call.headers["Authorization"] == f"Basic {basic}"

    def test_an_id_token_for_another_request_is_refused(self) -> None:
        synthetic = Provider()
        client = _client(synthetic)
        request = client.authorization_request()
        synthetic.id_token = synthetic.sign(nonce="a-different-request")

        with pytest.raises(AuthenticationError, match="failed validation"):
            client.exchange_code(request, "code-1")

    def test_a_refused_exchange_names_the_oauth_error_only(self) -> None:
        synthetic = Provider()
        synthetic.token_status = 400
        client = _client(synthetic)

        with pytest.raises(AuthenticationError, match="400 \\(invalid_grant\\)") as raised:
            client.exchange_code(client.authorization_request(), "code-1")

        assert "code-1" not in str(raised.value)

    def test_every_request_went_through_the_connection_to_the_issuer_origin(self) -> None:
        synthetic = Provider()
        client = _client(synthetic)
        request = client.authorization_request()
        synthetic.id_token = synthetic.sign(nonce=request.nonce)

        client.exchange_code(request, "code-1")

        assert {r.url.host for r in synthetic.requests} == {"idp.example.test"}
        assert len(synthetic.requests) == 3  # discovery, token, signing keys


# -- AuthenticationOwner -------------------------------------------------------


def _declared_ctx(**overrides: Any) -> SimpleNamespace:
    """A context declaring one provider, client and policy, and their connection."""
    declarations: dict[str, Any] = {
        "connections": [SimpleNamespace(name="idp", provider="http", base_url=ISSUER,
                                        timeout_seconds=5)],
        "identity_providers": [SimpleNamespace(name="dev", connection="idp")],
        "identity_provider_clients": [SimpleNamespace(
            name="rey_bff", provider="dev", policy="pkce_s256", client_id=CLIENT_ID,
            client_secret="env.REY_BFF_OIDC_CLIENT_SECRET", redirect_uri=None)],
        "authentication_policies": [SimpleNamespace(name="pkce_s256", pkce="S256", **LIFETIMES)],
    }
    declarations.update(overrides)
    return _ctx(**declarations)


class TestAuthenticationOwner:
    def test_a_client_is_built_with_its_references_resolved_by_identity(self) -> None:
        owner = AuthenticationOwner()
        ctx = _declared_ctx(config_path="/installations/test/owner-a.yaml")

        client = owner.client(ctx, "rey_bff")

        assert client.provider is owner.provider(ctx, "dev")
        assert client.policy is owner.policy(ctx, "pkce_s256")
        assert client.provider.issuer == ISSUER
        assert owner.client(ctx, "rey_bff") is client

    def test_an_undeclared_client_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="not declared"):
            AuthenticationOwner().client(_declared_ctx(), "missing")

    def test_a_client_naming_an_undeclared_provider_is_refused(self) -> None:
        ctx = _declared_ctx(identity_providers=[])

        with pytest.raises(ConfigError, match="identity_providers"):
            AuthenticationOwner().client(ctx, "rey_bff")

    def test_a_literal_client_secret_is_refused(self) -> None:
        ctx = _declared_ctx(identity_provider_clients=[SimpleNamespace(
            name="rey_bff", provider="dev", policy="pkce_s256", client_id=CLIENT_ID,
            client_secret=SECRET)])

        with pytest.raises(ConfigError, match="never as a value"):
            AuthenticationOwner().client(ctx, "rey_bff")

    def test_a_provider_on_a_database_connection_is_refused(self) -> None:
        ctx = _declared_ctx(
            config_path="/installations/test/owner-db.yaml",
            connections=[SimpleNamespace(name="idp", provider="postgres")],
        )

        with pytest.raises(ConfigError, match="http connection"):
            AuthenticationOwner().provider(ctx, "dev")

    def test_a_duplicate_declaration_is_refused(self) -> None:
        ctx = _declared_ctx(authentication_policies=[
            SimpleNamespace(name="pkce_s256", pkce="S256", **LIFETIMES),
            SimpleNamespace(name="pkce_s256", pkce="S256", **LIFETIMES),
        ])

        with pytest.raises(ConfigError, match="more than once"):
            AuthenticationOwner().policy(ctx, "pkce_s256")


# -- AuthenticationPolicy lifetimes (#1528) -------------------------------------


class TestPolicyLifetimes:
    def test_the_policy_carries_its_declared_lifetimes(self) -> None:
        policy = AuthenticationPolicy(name="p", pkce="S256", **LIFETIMES)

        assert (policy.session_idle_seconds, policy.session_max_seconds,
                policy.login_timeout_seconds) == (28800, 43200, 300)

    @pytest.mark.parametrize("field", sorted(LIFETIMES))
    @pytest.mark.parametrize("value", [None, 0, -1, "300", 1.5, True])
    def test_a_lifetime_that_is_not_positive_whole_seconds_is_refused(
        self, field: str, value: Any,
    ) -> None:
        with pytest.raises(ConfigError, match=field):
            AuthenticationPolicy(name="p", pkce="S256", **{**LIFETIMES, field: value})

    def test_an_undeclared_lifetime_is_refused_not_defaulted(self) -> None:
        ctx = _declared_ctx(
            config_path="/installations/test/policy-undeclared.yaml",
            authentication_policies=[SimpleNamespace(name="pkce_s256", pkce="S256")])

        with pytest.raises(ConfigError, match="session_idle_seconds"):
            AuthenticationOwner().policy(ctx, "pkce_s256")


# -- Logins and authenticated sessions (#1528) ----------------------------------


class Clock:
    """Monotonic seconds the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Login:
    """One owner over a synthetic provider, and the means to complete its logins."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, groups_claim: str | None = None) -> None:
        self.provider = Provider()
        self.clock = Clock()
        self.owner = AuthenticationOwner(clock=self.clock)
        self.ctx = _declared_ctx(
            config_path=f"/installations/test/login-{id(self)}.yaml",
            identity_provider_clients=[SimpleNamespace(
                name="rey_bff", provider="dev", policy="pkce_s256", client_id=CLIENT_ID,
                client_secret="env.REY_BFF_OIDC_CLIENT_SECRET", redirect_uri=REDIRECT_URI,
                groups_claim=groups_claim)],
        )
        connection = _connection(self.provider)
        monkeypatch.setattr("rey_lib.auth.owner.connection_owner",
                            lambda: SimpleNamespace(resolve=lambda ctx, name: connection))

    def begin(self) -> dict[str, str]:
        """Begin a login; answer the authorization request's query."""
        url = self.owner.begin_login(self.ctx, "rey_bff")
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))

    def complete(self, query: dict[str, str], code: str = "code-1", **claims: Any) -> Any:
        """Answer the callback for ``query`` with an ID token, and complete it."""
        self.provider.id_token = self.provider.sign(**{"nonce": query["nonce"], **claims})
        return self.owner.complete_login(self.ctx, "rey_bff", query["state"], code)


@pytest.fixture
def login(monkeypatch: pytest.MonkeyPatch) -> Login:
    return Login(monkeypatch)


class TestLogin:
    def test_a_completed_login_is_a_session_of_the_validated_subject(self, login: Login) -> None:
        session = login.complete(login.begin())

        assert (session.subject, session.issuer, session.client, session.provider) == (
            "user-1", ISSUER, "rey_bff", "dev")
        assert login.owner.validate_session(session.id) is session

    def test_the_session_holds_the_validated_preferred_username(self, login: Login) -> None:
        # The name the signed-in user is shown by (#1632), from the same validated claims.
        session = login.complete(login.begin(), preferred_username="joe")

        assert session.login == "joe"

    def test_a_token_without_a_preferred_username_holds_none(self, login: Login) -> None:
        assert login.complete(login.begin()).login == ""

    def test_the_session_id_is_opaque_unpredictable_and_not_a_token(self, login: Login) -> None:
        first = login.complete(login.begin())
        second = login.complete(login.begin())

        assert first.id != second.id
        assert len(first.id) >= 43
        assert first.id not in (login.provider.id_token, "user-1", ISSUER)

    def test_nothing_about_a_session_is_in_its_repr(self, login: Login) -> None:
        session = login.complete(login.begin())

        assert session.id not in repr(session)
        assert "user-1" not in repr(session)

    def test_a_replayed_callback_is_refused(self, login: Login) -> None:
        query = login.begin()
        login.complete(query)

        with pytest.raises(AuthenticationError, match="already used"):
            login.complete(query)

    def test_a_callback_whose_exchange_failed_cannot_be_replayed(self, login: Login) -> None:
        query = login.begin()
        login.provider.token_status = 400
        with pytest.raises(AuthenticationError, match="invalid_grant"):
            login.complete(query)
        login.provider.token_status = 200

        with pytest.raises(AuthenticationError, match="already used"):
            login.complete(query)

    def test_a_state_this_server_never_began_is_refused(self, login: Login) -> None:
        query = {**login.begin(), "state": "forged"}

        with pytest.raises(AuthenticationError, match="no login this server began"):
            login.complete(query)

    def test_a_login_past_its_timeout_is_refused_before_any_exchange(self, login: Login) -> None:
        query = login.begin()
        login.clock.now += 300

        with pytest.raises(AuthenticationError):
            login.complete(query)
        assert not [r for r in login.provider.requests if r.url.path.endswith("/token")]

    def test_concurrent_logins_have_independent_state_and_nonce(self, login: Login) -> None:
        first, second = login.begin(), login.begin()

        assert first["state"] != second["state"] and first["nonce"] != second["nonce"]
        assert login.complete(second).subject == "user-1"
        assert login.complete(first).subject == "user-1"

    def test_one_logins_nonce_does_not_complete_another(self, login: Login) -> None:
        first, second = login.begin(), login.begin()
        login.provider.id_token = login.provider.sign(nonce=second["nonce"])

        with pytest.raises(AuthenticationError, match="failed validation"):
            login.owner.complete_login(login.ctx, "rey_bff", first["state"], "code-1")

    @pytest.mark.parametrize("claims", [
        {"aud": "another_client"},
        {"iss": "https://other.example.test/realms/rey"},
        {"exp": int(time.time()) - 60},
    ], ids=["audience", "issuer", "expired"])
    def test_an_invalid_id_token_makes_no_session(self, login: Login,
                                                  claims: dict[str, Any]) -> None:
        with pytest.raises(AuthenticationError, match="failed validation"):
            login.complete(login.begin(), **claims)
        assert not login.owner._sessions

    def test_a_tampered_id_token_makes_no_session(self, login: Login) -> None:
        query = login.begin()
        header, _payload, signature = login.provider.sign(nonce=query["nonce"]).split(".")
        forged = base64.urlsafe_b64encode(
            f'{{"iss":"{ISSUER}","sub":"admin","aud":"{CLIENT_ID}","nonce":"{query["nonce"]}",'
            f'"iat":{int(time.time())},"exp":{int(time.time()) + 300}}}'.encode()
        ).rstrip(b"=").decode()
        login.provider.id_token = f"{header}.{forged}.{signature}"

        with pytest.raises(AuthenticationError, match="failed validation"):
            login.owner.complete_login(login.ctx, "rey_bff", query["state"], "code-1")
        assert not login.owner._sessions


class TestSessionLifetime:
    def test_an_idle_session_expires(self, login: Login) -> None:
        session = login.complete(login.begin())
        login.clock.now += 28800

        with pytest.raises(AuthenticationError):
            login.owner.validate_session(session.id)

    def test_use_resets_the_idle_limit(self, login: Login) -> None:
        session = login.complete(login.begin())
        login.clock.now += 20000
        login.owner.validate_session(session.id)
        login.clock.now += 20000  # 40000 since creation: past idle unless use reset it

        assert login.owner.validate_session(session.id) is session

    def test_the_absolute_limit_holds_despite_activity(self, login: Login) -> None:
        session = login.complete(login.begin())
        for _ in range(4):
            login.clock.now += 10000
            login.owner.validate_session(session.id)
        login.clock.now += 3200  # 43200 since creation, never idle

        with pytest.raises(AuthenticationError):
            login.owner.validate_session(session.id)

    def test_an_expired_session_cannot_be_found_again(self, login: Login) -> None:
        session = login.complete(login.begin())
        login.clock.now += 43200
        with pytest.raises(AuthenticationError):
            login.owner.validate_session(session.id)
        login.clock.now = 1000.0

        with pytest.raises(AuthenticationError):
            login.owner.validate_session(session.id)

    def test_a_revoked_session_cannot_be_reused(self, login: Login) -> None:
        session = login.complete(login.begin())
        login.owner.revoke_session(session.id)

        with pytest.raises(AuthenticationError):
            login.owner.validate_session(session.id)

    def test_a_restart_ends_every_session(self, login: Login,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
        session = login.complete(login.begin())
        restarted = Login(monkeypatch)

        with pytest.raises(AuthenticationError):
            restarted.owner.validate_session(session.id)

    def test_closing_the_owner_ends_sessions_and_pending_logins(self, login: Login) -> None:
        query = login.begin()
        session = login.complete(login.begin())
        login.owner.close()

        with pytest.raises(AuthenticationError):
            login.owner.validate_session(session.id)
        with pytest.raises(AuthenticationError):
            login.complete(query)


class TestNothingIsLogged:
    def test_no_code_token_secret_nonce_or_session_id_reaches_the_log(
        self, login: Login, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level("DEBUG")
        query = login.begin()
        session = login.complete(query, code="the-authorization-code")
        login.owner.validate_session(session.id)
        login.owner.revoke_session(session.id)

        logged = caplog.text
        for value in (session.id, login.provider.id_token, SECRET, query["nonce"],
                      query["state"], "the-authorization-code", query["code_challenge"]):
            assert value not in logged


class TestAuthenticationEventsAreRecorded:
    """Each event once, where it occurs, with the user and provider (#1531)."""

    @staticmethod
    def _events(caplog: pytest.LogCaptureFixture, event: str) -> list[str]:
        return [r.getMessage() for r in caplog.records
                if r.name == "rey_lib.auth.owner" and event in r.getMessage()]

    def test_a_sign_in_is_recorded_once_with_its_user_and_provider(
        self, login: Login, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level("INFO")
        session = login.complete(login.begin())

        assert self._events(caplog, "signed in") == [
            f"identity provider dev: signed in subject=user-1 issuer={ISSUER} client=rey_bff"]
        assert session.id not in caplog.text

    def test_an_expired_session_is_recorded_once_with_its_user_and_provider(
        self, login: Login, caplog: pytest.LogCaptureFixture,
    ) -> None:
        session = login.complete(login.begin())
        caplog.set_level("INFO")
        login.clock.now += 43200
        for _ in range(2):
            with pytest.raises(AuthenticationError):
                login.owner.validate_session(session.id)

        assert self._events(caplog, "session expired") == [
            f"identity provider dev: session expired subject=user-1 issuer={ISSUER} "
            "client=rey_bff"]
        assert session.id not in caplog.text


# -- The browser-facing contract: fail closed (#1529) -------------------------------


class TestBrowserSessionCookie:
    def _owner_and_ctx(self, monkeypatch: pytest.MonkeyPatch,
                       redirect_uri: str | None) -> tuple[AuthenticationOwner, Any]:
        login = Login(monkeypatch)
        login.ctx.identity_provider_clients[0].redirect_uri = redirect_uri
        return login.owner, login.ctx

    def test_a_valid_configuration_answers_the_cookie_for_the_origin(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner, ctx = self._owner_and_ctx(monkeypatch, "http://127.0.0.1:8765/auth/callback")

        cookie = owner.browser_session_cookie(ctx, "rey_bff", "http://127.0.0.1:8765")

        assert cookie.origin == "http://127.0.0.1:8765" and not cookie.secure

    @pytest.mark.parametrize("name", ["", "   ", None])
    def test_no_client_named_is_refused_and_none_is_chosen(
        self, monkeypatch: pytest.MonkeyPatch, name: Any,
    ) -> None:
        owner, ctx = self._owner_and_ctx(monkeypatch, "http://127.0.0.1:8765/auth/callback")

        with pytest.raises(ConfigError, match="No identity provider client is named"):
            owner.browser_session_cookie(ctx, name, "http://127.0.0.1:8765")
        assert not owner._held

    def test_an_undeclared_client_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        owner, ctx = self._owner_and_ctx(monkeypatch, "http://127.0.0.1:8765/auth/callback")

        with pytest.raises(ConfigError, match="not declared"):
            owner.browser_session_cookie(ctx, "missing", "http://127.0.0.1:8765")

    def test_an_incomplete_policy_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        owner, ctx = self._owner_and_ctx(monkeypatch, "http://127.0.0.1:8765/auth/callback")
        ctx.authentication_policies = [SimpleNamespace(name="pkce_s256", pkce="S256")]

        with pytest.raises(ConfigError, match="session_idle_seconds"):
            owner.browser_session_cookie(ctx, "rey_bff", "http://127.0.0.1:8765")

    def test_no_redirect_uri_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        owner, ctx = self._owner_and_ctx(monkeypatch, None)

        with pytest.raises(ConfigError, match="redirect_uri"):
            owner.browser_session_cookie(ctx, "rey_bff", "http://127.0.0.1:8765")

    def test_a_redirect_uri_off_the_origin_is_refused(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner, ctx = self._owner_and_ctx(monkeypatch, "http://localhost:8765/auth/callback")

        with pytest.raises(ConfigError, match="same"):
            owner.browser_session_cookie(ctx, "rey_bff", "http://127.0.0.1:8765")

    def test_plain_http_off_loopback_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        owner, ctx = self._owner_and_ctx(monkeypatch, "http://0.0.0.0:8765/auth/callback")

        with pytest.raises(ConfigError, match="HTTPS"):
            owner.browser_session_cookie(ctx, "rey_bff", "http://0.0.0.0:8765")


# -- SessionCookie (#1528) -------------------------------------------------------


class TestSessionCookie:
    def test_http_loopback_is_httponly_lax_path_root_host_only_and_not_secure(self) -> None:
        cookie = SessionCookie("http://127.0.0.1:8765")

        header = cookie.issue("abc_DEF-123", 43200)

        assert header == "rey_session=abc_DEF-123; Max-Age=43200; Path=/; HttpOnly; SameSite=Lax"
        assert "Domain" not in header and not cookie.secure

    def test_https_is_secure(self) -> None:
        cookie = SessionCookie("https://console.example.test")

        assert cookie.issue("abc", 60).endswith("; Secure")
        assert cookie.expire().endswith("; Secure")

    def test_the_expiring_cookie_carries_nothing_and_ends_now(self) -> None:
        assert SessionCookie("http://127.0.0.1:8765").expire() == (
            "rey_session=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax")

    @pytest.mark.parametrize("origin", [
        "http://0.0.0.0:8765", "http://192.168.1.10:8765", "http://console.example.test",
        "http://localhost:8765",
    ])
    def test_plain_http_off_loopback_is_refused(self, origin: str) -> None:
        with pytest.raises(ConfigError, match="HTTPS"):
            SessionCookie(origin)

    def test_ipv6_loopback_is_accepted(self) -> None:
        assert SessionCookie("http://[::1]:8765").origin == "http://[::1]:8765"

    @pytest.mark.parametrize("origin", [
        "http://127.0.0.1:8765/auth", "http://127.0.0.1:8765?x=1", "ftp://127.0.0.1"])
    def test_what_is_not_an_origin_is_refused(self, origin: str) -> None:
        with pytest.raises(ConfigError):
            SessionCookie(origin)

    def test_the_redirect_uri_must_be_on_the_browser_facing_origin(self) -> None:
        cookie = SessionCookie("http://127.0.0.1:8765")
        cookie.require_on_origin("http://127.0.0.1:8765/auth/callback")

        for other in ("http://localhost:8765/auth/callback",
                      "http://127.0.0.1:8766/auth/callback",
                      "https://127.0.0.1:8765/auth/callback"):
            with pytest.raises(ConfigError, match="same"):
                cookie.require_on_origin(other)

    def test_only_an_opaque_id_is_issued(self) -> None:
        cookie = SessionCookie("http://127.0.0.1:8765")

        for bad in ("", "a;b", "a b", "a=b"):
            with pytest.raises(ConfigError):
                cookie.issue(bad, 60)
        with pytest.raises(ConfigError):
            cookie.issue("abc", 0)

    def test_the_session_id_is_read_from_the_cookie_header(self) -> None:
        cookie = SessionCookie("http://127.0.0.1:8765")

        assert cookie.session_id("theme=dark; rey_session=abc_DEF-1") == "abc_DEF-1"
        assert cookie.session_id(None) == ""
        assert cookie.session_id('rey_session="a;b"') == ""
        assert cookie.session_id("other=1") == ""

    def test_a_request_from_this_origin_passes(self) -> None:
        SessionCookie("http://127.0.0.1:8765").require_same_origin("http://127.0.0.1:8765")

    @pytest.mark.parametrize("origin", [
        None, "", "null", "http://localhost:8765", "http://evil.example.test",
        "http://127.0.0.1:8766"])
    def test_a_missing_or_foreign_origin_is_refused(self, origin: Any) -> None:
        with pytest.raises(AuthenticationError, match="refused"):
            SessionCookie("http://127.0.0.1:8765").require_same_origin(origin)


# -- installation membership (#1557) -----------------------------------------------------


def _installation(group: str | None) -> SimpleNamespace:
    """An installation's context: its identity and its security block."""
    security = SimpleNamespace(keycloak_group=group) if group is not None else SimpleNamespace()
    return SimpleNamespace(installation=SimpleNamespace(name="local"), security=security)


class TestGroupMembership:
    def test_a_login_carries_the_groups_the_declared_claim_names(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        login = Login(monkeypatch, groups_claim="groups")

        session = login.complete(login.begin(), groups=["local", "console"])

        assert session.groups == frozenset({"local", "console"})
        assert session.is_member_of("local") and not session.is_member_of("admin")

    def test_a_client_declaring_no_claim_makes_a_session_of_no_group(
            self, login: Login) -> None:
        session = login.complete(login.begin(), groups=["local"])

        assert session.groups == frozenset()

    def test_a_token_without_the_claim_is_a_session_of_no_group(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        login = Login(monkeypatch, groups_claim="groups")

        assert login.complete(login.begin()).groups == frozenset()

    @pytest.mark.parametrize("value", ["local", [1, 2], {"local": True}, ["local", None]],
                             ids=["string", "numbers", "object", "mixed"])
    def test_a_claim_that_is_not_a_list_of_names_is_refused(
            self, monkeypatch: pytest.MonkeyPatch, value: Any) -> None:
        login = Login(monkeypatch, groups_claim="groups")

        with pytest.raises(AuthenticationError, match="not a list of group names"):
            login.complete(login.begin(), groups=value)
        assert login.owner._sessions == {}

    def test_a_client_declaring_no_claim_holds_none(self) -> None:
        assert _client(Provider()).groups_claim is None


# -- the user's authorized database roles (#1617) --------------------------------------


def _access_token(claims: dict[str, Any]) -> str:
    """A compact access token carrying ``claims``; its signature is the database's to verify."""
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'RS256', 'typ': 'at+jwt'})}.{part(claims)}.c2lnbmF0dXJl"


def _roles_client(claim: str | None) -> IdentityProviderClient:
    client = _client(Provider())
    return IdentityProviderClient(
        name=client.name, client_id=client.client_id, client_secret=client.client_secret,
        secrets=SecretResolver.for_context(_ctx()), provider=client.provider,
        policy=client.policy, redirect_uri=client.redirect_uri, database_roles_claim=claim)


class TestDatabaseRoles:
    def test_the_roles_are_the_access_tokens_declared_claim(self) -> None:
        token = _access_token({"rey_database_roles": ["rey_llm_developer"], "sub": "s"})

        assert owner_module._database_roles(
            _roles_client("rey_database_roles"), token) == ("rey_llm_developer",)

    def test_no_declared_claim_or_no_carried_claim_is_no_role(self) -> None:
        token = _access_token({"sub": "s"})

        assert owner_module._database_roles(_roles_client(None), token) == ()
        assert owner_module._database_roles(_roles_client("rey_database_roles"), token) == ()

    @pytest.mark.parametrize("value", ["rey_admin", [1], [""]])
    def test_a_claim_that_is_not_a_list_of_role_names_is_refused(self, value: Any) -> None:
        token = _access_token({"rey_database_roles": value})

        with pytest.raises(AuthenticationError, match="not a list of role names"):
            owner_module._database_roles(_roles_client("rey_database_roles"), token)


# -- ending the provider's session (#1572) ------------------------------------------------


class TestEndSession:
    def test_the_end_session_url_is_the_providers_endpoint_naming_this_client(self) -> None:
        assert _client(Provider()).end_session_url() == (
            f"{ISSUER}/protocol/openid-connect/logout?client_id={CLIENT_ID}")

    def test_the_hint_and_the_registered_return_make_it_one_step(self) -> None:
        client = _client(Provider(), post_logout_redirect_uri="https://console.example.test/")

        url = urllib.parse.urlsplit(client.end_session_url("an.id.token"))

        assert dict(urllib.parse.parse_qsl(url.query)) == {
            "client_id": CLIENT_ID, "id_token_hint": "an.id.token",
            "post_logout_redirect_uri": "https://console.example.test/"}

    def test_a_post_logout_pattern_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="post_logout_redirect_uri"):
            _client(Provider(), post_logout_redirect_uri="https://console.example.test/*")

    def test_a_revoked_session_answers_itself_and_its_hint(self, login: Login) -> None:
        session = login.complete(login.begin())

        ended = login.owner.revoke_session(session.id)

        assert ended is session
        assert session.id_token == login.provider.id_token
        assert session.id_token not in repr(session)
        assert "id_token_hint=" in login.owner.end_session_url(login.ctx, "rey_bff", ended)

    def test_a_provider_without_an_end_session_endpoint_is_refused(self) -> None:
        provider = Provider()
        provider.discovery = _discovery(end_session_endpoint="")

        with pytest.raises(AuthenticationError, match="end_session_endpoint"):
            _client(provider).end_session_url()

    def test_the_owner_answers_its_declared_clients_end_session_url(
            self, login: Login) -> None:
        assert login.owner.end_session_url(login.ctx, "rey_bff") == (
            f"{ISSUER}/protocol/openid-connect/logout?client_id={CLIENT_ID}")


class TestInstallationAccess:
    def test_a_member_of_the_declared_group_may_open_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        login = Login(monkeypatch, groups_claim="groups")
        session = login.complete(login.begin(), groups=["local"])

        assert login.owner.may_open(session, _installation("local")) is True

    def test_a_non_member_may_not(self, monkeypatch: pytest.MonkeyPatch) -> None:
        login = Login(monkeypatch, groups_claim="groups")
        session = login.complete(login.begin(), groups=["console"])

        assert login.owner.may_open(session, _installation("local")) is False

    def test_no_session_may_not(self) -> None:
        assert AuthenticationOwner().may_open(None, _installation("local")) is False

    @pytest.mark.parametrize("group", [None, "", "  "], ids=["absent", "empty", "blank"])
    def test_an_installation_declaring_no_group_is_a_configuration_failure(
            self, group: str | None) -> None:
        with pytest.raises(ConfigError, match="'local': security.keycloak_group is not declared"):
            AuthenticationOwner().may_open(None, _installation(group))

    def test_a_dict_security_block_is_read_as_a_namespace_is(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        login = Login(monkeypatch, groups_claim="groups")
        session = login.complete(login.begin(), groups=["local"])
        ctx = SimpleNamespace(installation=SimpleNamespace(name="local"),
                              security={"keycloak_group": "local"})

        assert login.owner.may_open(session, ctx) is True
