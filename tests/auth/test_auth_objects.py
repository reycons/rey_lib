"""The authentication objects (#1527): ownership, references and OIDC protocol behaviour.

Synthetic only; nothing reaches the network. The provider is answered through
``HttpConnection``'s public ``transport=`` boundary, so every request these
objects make is seen here -- which is also the proof that they make none any
other way.
"""

from __future__ import annotations

import base64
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
)
from rey_lib.errors.error_utils import AuthenticationError, ConfigError
from rey_lib.secrets import SecretReference, SecretResolver
from rey_lib.web_utils import HttpConnection

ISSUER = "https://idp.example.test/realms/rey"
CLIENT_ID = "rey_bff"
REDIRECT_URI = "https://console.example.test/auth/callback"
SECRET = "synthetic-client-secret"

Handler = Callable[[httpx.Request], httpx.Response]


def _discovery(**overrides: Any) -> dict[str, Any]:
    """A provider metadata document for ISSUER."""
    document = {
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/protocol/openid-connect/auth",
        "token_endpoint": f"{ISSUER}/protocol/openid-connect/token",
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


def _client(provider: Provider, redirect_uri: str | None = REDIRECT_URI) -> IdentityProviderClient:
    return IdentityProviderClient(
        name="rey_bff", client_id=CLIENT_ID,
        client_secret=SecretReference.from_declaration(
            "env.REY_BFF_OIDC_CLIENT_SECRET", owner="test"),
        secrets=SecretResolver.for_context(_ctx()),
        provider=IdentityProvider(name="dev", connection=_connection(provider)),
        policy=AuthenticationPolicy(name="pkce_s256", pkce="S256"),
        redirect_uri=redirect_uri,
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
                policy=AuthenticationPolicy(name="pkce_s256", pkce="S256"),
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
            AuthenticationPolicy(name="p", pkce=pkce)

    def test_the_challenge_is_s256(self) -> None:
        verifier = "a" * 64
        challenge = AuthenticationPolicy(name="p", pkce="S256").pkce_challenge(verifier)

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

        claims = client.exchange_code(request, "code-1")

        assert claims["sub"] == "user-1"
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
        "authentication_policies": [SimpleNamespace(name="pkce_s256", pkce="S256")],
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
            SimpleNamespace(name="pkce_s256", pkce="S256"),
            SimpleNamespace(name="pkce_s256", pkce="S256"),
        ])

        with pytest.raises(ConfigError, match="more than once"):
            AuthenticationOwner().policy(ctx, "pkce_s256")
