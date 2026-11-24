"""A session's access and refresh tokens, owned by AuthenticationOwner (#1578).

Where the session's client declares a database scope, the login's access and
refresh tokens are held beside the session -- never on it -- and
``access_grant`` answers the current access token, refreshing it once it is within
the policy's ``token_refresh_seconds`` of expiry. A refresh the provider refuses
ends the session; a grant ends with its session. A client declaring no database
scope keeps nothing, as before. Synthetic only; nothing reaches the network.
"""

from __future__ import annotations

import urllib.parse
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from rey_lib.auth import AuthenticationOwner
from rey_lib.errors.error_utils import AuthenticationError, ConfigError
from tests.auth.test_auth_objects import (
    CLIENT_ID, LIFETIMES, REDIRECT_URI, Clock, Provider, _connection, _declared_ctx,
)

#: The declared refresh margin these tests use, as a policy declaration carries it.
REFRESH_SECONDS = 60
#: The access-token lifetime the synthetic provider issues.
LIFETIME = 300


class TokenProvider(Provider):
    """A provider issuing access and refresh tokens, numbered, and refreshing them."""

    def __init__(self) -> None:
        super().__init__()
        self.issued = 0
        self.refused_refresh = False
        self.refused_client_credentials = False
        self.grant_types: list[str] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/token"):
            return super().answer(request)
        self.requests.append(request)
        form = dict(urllib.parse.parse_qsl(request.content.decode()))
        self.grant_types.append(form.get("grant_type", ""))
        if form.get("grant_type") == "refresh_token" and self.refused_refresh:
            return httpx.Response(400, json={"error": "invalid_grant"})
        if form.get("grant_type") == "client_credentials" and self.refused_client_credentials:
            return httpx.Response(401, json={"error": "unauthorized_client"})
        self.issued += 1
        body: dict[str, Any] = {"access_token": f"access-{self.issued}", "token_type": "Bearer",
                                "expires_in": LIFETIME, "refresh_token": f"refresh-{self.issued}"}
        if form.get("grant_type") == "authorization_code":
            body["id_token"] = self.id_token
        return httpx.Response(200, json=body)


class WallClock:
    """Seconds since the epoch, moved by hand."""

    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class Grants:
    """One owner over a token-issuing provider whose client declares a database scope."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *,
                 database_scope: str | None = "rey_database",
                 token_refresh_seconds: int | None = REFRESH_SECONDS) -> None:
        monkeypatch.setenv("REY_BFF_OIDC_CLIENT_SECRET", "synthetic-client-secret")
        self.provider = TokenProvider()
        self.wall = WallClock()
        self.owner = AuthenticationOwner(clock=Clock(), wall_clock=self.wall)
        policy = {"name": "pkce_s256", "pkce": "S256", **LIFETIMES}
        if token_refresh_seconds is not None:
            policy["token_refresh_seconds"] = token_refresh_seconds
        self.ctx = _declared_ctx(
            config_path=f"/installations/test/grants-{id(self)}.yaml",
            identity_provider_clients=[SimpleNamespace(
                name="rey_bff", provider="dev", policy="pkce_s256", client_id=CLIENT_ID,
                client_secret="env.REY_BFF_OIDC_CLIENT_SECRET", redirect_uri=REDIRECT_URI,
                database_scope=database_scope)],
            authentication_policies=[SimpleNamespace(**policy)],
        )
        connection = _connection(self.provider)
        monkeypatch.setattr("rey_lib.auth.owner.connection_owner",
                            lambda: SimpleNamespace(resolve=lambda ctx, name: connection))

    def sign_in(self, **claims: Any) -> Any:
        """Begin and complete one login; answer its session."""
        url = self.owner.begin_login(self.ctx, "rey_bff")
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.scope = query["scope"]
        self.provider.id_token = self.provider.sign(
            **{"nonce": query["nonce"], "preferred_username": "user_a", **claims})
        return self.owner.complete_login(self.ctx, "rey_bff", query["state"], "code-1")


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> Grants:
    return Grants(monkeypatch)


class TestTheSignInAsksForADatabaseLogin:
    def test_the_database_scope_is_requested_beside_openid(self, grants: Grants) -> None:
        grants.sign_in()

        assert grants.scope == "openid rey_database"

    def test_the_grant_names_the_login_issuer_client_and_expiry(self, grants: Grants) -> None:
        session = grants.sign_in()

        grant = grants.owner.access_grant(session)

        assert (grant.login, grant.issuer, grant.client_id) == (
            "user_a", grants.provider.discovery["issuer"], CLIENT_ID)
        assert grant.access_token == "access-1"
        assert grant.expires_at == grants.wall.now + LIFETIME

    def test_the_grant_carries_the_validated_subject(self, grants: Grants) -> None:
        """The sub the ID token was validated with: with the issuer, the external identity."""
        session = grants.sign_in()

        assert grants.owner.access_grant(session).subject == session.subject

    def test_a_sign_in_naming_no_preferred_username_keeps_its_grant(
            self, grants: Grants) -> None:
        session = grants.sign_in(preferred_username="")

        grant = grants.owner.access_grant(session)

        assert grant.access_token == "access-1" and grant.login == ""

    def test_a_client_declaring_no_database_scope_keeps_nothing(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        plain = Grants(monkeypatch, database_scope=None)
        session = plain.sign_in()

        assert plain.scope == "openid"
        assert plain.owner.access_grant(session) is None

    def test_a_database_scope_without_a_refresh_margin_is_refused(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        unrefreshable = Grants(monkeypatch, token_refresh_seconds=None)

        with pytest.raises(ConfigError, match="declares no token_refresh_seconds"):
            unrefreshable.owner.client(unrefreshable.ctx, "rey_bff")


class TestTheTokenIsRefreshedBeforeItExpires:
    def test_a_token_outside_the_margin_is_answered_as_it_is(self, grants: Grants) -> None:
        session = grants.sign_in()
        grants.wall.now += LIFETIME - REFRESH_SECONDS - 1

        assert grants.owner.access_grant(session).access_token == "access-1"
        assert grants.provider.grant_types == ["authorization_code"]

    def test_a_token_within_the_margin_is_refreshed_with_the_refresh_token(
            self, grants: Grants) -> None:
        session = grants.sign_in()
        grants.wall.now += LIFETIME - REFRESH_SECONDS

        grant = grants.owner.access_grant(session)

        assert grant.access_token == "access-2"
        assert grant.expires_at == grants.wall.now + LIFETIME
        refresh = dict(urllib.parse.parse_qsl(grants.provider.requests[-1].content.decode()))
        assert refresh == {"grant_type": "refresh_token", "refresh_token": "refresh-1"}

    def test_the_rotated_refresh_token_is_the_one_used_next(self, grants: Grants) -> None:
        session = grants.sign_in()
        grants.wall.now += LIFETIME
        grants.owner.access_grant(session)
        grants.wall.now += LIFETIME

        grants.owner.access_grant(session)

        refresh = dict(urllib.parse.parse_qsl(grants.provider.requests[-1].content.decode()))
        assert refresh["refresh_token"] == "refresh-2"

    def test_a_refused_refresh_ends_the_session(self, grants: Grants) -> None:
        session = grants.sign_in()
        grants.provider.refused_refresh = True
        grants.wall.now += LIFETIME

        with pytest.raises(AuthenticationError, match="could not be renewed"):
            grants.owner.access_grant(session)
        with pytest.raises(AuthenticationError):
            grants.owner.validate_session(session.id)

    def test_a_refused_refresh_records_the_revocation_once_and_no_token(
        self, grants: Grants, caplog: pytest.LogCaptureFixture,
    ) -> None:
        session = grants.sign_in()
        held = grants.owner._grants[session.id].grant
        grants.provider.refused_refresh = True
        grants.wall.now += LIFETIME
        caplog.set_level("DEBUG")

        with pytest.raises(AuthenticationError):
            grants.owner.access_grant(session)

        revoked = [r.getMessage() for r in caplog.records if "session revoked" in r.getMessage()]
        assert len(revoked) == 1
        assert "identity provider dev:" in revoked[0]
        assert f"subject={session.subject}" in revoked[0]
        assert "the sign-in could not be renewed" in revoked[0]
        for secret in (session.id, held.access_token, held.refresh_token):
            assert secret not in caplog.text


class TestTheGrantEndsWithItsSession:
    def test_a_revoked_session_has_no_grant(self, grants: Grants) -> None:
        session = grants.sign_in()

        grants.owner.revoke_session(session.id)

        with pytest.raises(AuthenticationError, match="No authenticated session"):
            grants.owner.access_grant(session)

    def test_nothing_about_a_token_is_in_the_reprs(self, grants: Grants) -> None:
        session = grants.sign_in()
        grant = grants.owner.access_grant(session)

        for shown in (repr(session), repr(grant), repr(grants.owner)):
            assert "access-1" not in shown and "refresh-1" not in shown


class TestTheClientCredentialsGrant:
    """#1617: a client's own access token, requested with its credential; no user."""

    def test_the_grant_is_requested_with_the_database_scope(self, grants: Grants) -> None:
        client = grants.owner.client(grants.ctx, "rey_bff")

        grant = client.client_credentials()

        form = dict(urllib.parse.parse_qsl(grants.provider.requests[-1].content.decode()))
        assert form == {"grant_type": "client_credentials", "scope": "rey_database"}
        assert grants.provider.requests[-1].headers["Authorization"].startswith("Basic ")
        assert (grant.access_token, grant.expires_in) == ("access-1", LIFETIME)

    def test_each_grant_is_a_new_token(self, grants: Grants) -> None:
        client = grants.owner.client(grants.ctx, "rey_bff")

        first, second = client.client_credentials(), client.client_credentials()

        assert (first.access_token, second.access_token) == ("access-1", "access-2")
        assert grants.provider.grant_types == ["client_credentials", "client_credentials"]

    def test_a_refused_grant_is_an_authentication_error(self, grants: Grants) -> None:
        client = grants.owner.client(grants.ctx, "rey_bff")
        grants.provider.refused_client_credentials = True

        with pytest.raises(AuthenticationError, match="unauthorized_client"):
            client.client_credentials()
