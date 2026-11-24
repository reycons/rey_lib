"""ConnectionOwner's user context: a connection that logs in as the signed-in user (#1578).

A record declaring ``authentication.type: 'signed_in_user'`` is held per signed-in user,
opens with the credential presented for that user and no other, is refused for a
context naming no user, and is ended when the user's credential is withdrawn. A
handle opened with a token that has since expired is closed, never reused. Every
other record -- the automation context -- is held exactly as before.

The PostgreSQL half is proved in layers: the opener's connect arguments, and real
psycopg through SQLAlchemy presenting the token on its physical connect (the
OAUTHBEARER test server from test_postgres_oauth). The server-side validation is
the #1565 proof's.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from rey_lib.db import connection as connection_module
from rey_lib.db import postgres_utils
from rey_lib.db._sqlalchemy import open_connection
from rey_lib.db.connection import DATABASE_IDENTITY_ATTR, ConnectionOwner
from rey_lib.db.db_adapter import DBAdapter
from rey_lib.db.postgres_oauth import oauth_bearer_hook
from rey_lib.db.user_credential import UserCredential
from rey_lib.errors.error_utils import ConfigError, DatabaseError
from rey_lib.tree.database import connection_snapshot
from tests.test_postgres_oauth import DISCOVERY, OAuthServer, _bearer

ISSUER = "https://auth.example.test/realms/rey"
USER_RECORD = {"name": "Rey Apps", "provider": "postgres", "host": "127.0.0.1", "port": 5432,
               "database": "rey_apps", "username": "configured_role",
               "authentication": {"type": "signed_in_user"}}
AUTOMATION_RECORD = {"name": "control", "provider": "postgres", "host": "127.0.0.1",
                     "port": 5432, "database": "rey_apps", "username": "rey_loader",
                     "password": "env:REY_LOADER_PASSWORD"}


def _ctx(identity: str = "") -> SimpleNamespace:
    ctx = SimpleNamespace(config_path="/installations/console/installation.yaml",
                          connections=[USER_RECORD, AUTOMATION_RECORD])
    if identity:
        setattr(ctx, DATABASE_IDENTITY_ATTR, identity)
    return ctx


def _credential(role: str, *, token: str = "", expires_in: float = 300) -> UserCredential:
    # The user's authorized database role travels with the credential (#1617).
    return UserCredential(login=role, issuer=ISSUER, client_id="rey_bff",
                           token=token or f"token-of-{role}", expires_at=time.time() + expires_in,
                           database_roles=(role,))


class _Handle:
    def __init__(self, credential: Any) -> None:
        self.credential = credential
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """Every handle the backend is asked to open: the record's name and the credential source."""
    calls: list[tuple[str, Any]] = []

    def get_connection(config: Any, *, ctx: Any = None, credential: Any = None,
                       role: str | None = None) -> _Handle:
        name = config["name"] if isinstance(config, dict) else config.name
        calls.append((name, credential))
        handle = _Handle(credential)
        handle.role = role
        return handle

    monkeypatch.setattr(connection_module._db, "get_connection", get_connection)
    return calls


class TestEachUserHasTheirOwnConnection:
    def test_two_users_are_held_apart_and_one_user_is_held_once(self, opened: Any) -> None:
        owner = ConnectionOwner()
        admin = owner.resolve(_ctx("sub-a"), "Rey Apps")
        developer = owner.resolve(_ctx("sub-b"), "Rey Apps")

        assert admin is not developer
        assert owner.resolve(_ctx("sub-a"), "Rey Apps") is admin

    def test_each_opens_with_its_own_users_credential(self, opened: Any) -> None:
        owner = ConnectionOwner()
        owner.present("sub-a", _credential("user_a"))
        owner.present("sub-b", _credential("user_b"))

        owner.resolve(_ctx("sub-a"), "Rey Apps").handle()
        owner.resolve(_ctx("sub-b"), "Rey Apps").handle()

        assert [source().login for _, source in opened] == ["user_a", "user_b"]

    def test_a_refreshed_credential_is_the_one_answered(self, opened: Any) -> None:
        owner = ConnectionOwner()
        owner.present("sub-a", _credential("user_a", token="first"))
        owner.resolve(_ctx("sub-a"), "Rey Apps").handle()
        refreshed = _credential("user_a", token="second")

        owner.present("sub-a", refreshed)

        ((_, source),) = opened
        assert source() is refreshed

    def test_one_human_can_request_two_roles_without_sharing_handles(self, opened: Any) -> None:
        owner = ConnectionOwner()
        credential = _credential("user_a", token="opaque-human-token")
        owner.present("sub-a", credential)
        first = owner.resolve(_ctx("sub-a"), "Rey Apps", role="configured_role")
        second = owner.resolve(_ctx("sub-a"), "Rey Apps", role="rey_loader")

        # Unrequested, the login is the user's own authorized role (#1617) -- never the
        # record's username, so it is neither connection requested above.
        own = owner.resolve(_ctx("sub-a"), "Rey Apps")

        assert first is not second
        assert own is not first and own is not second
        assert second is owner.resolve(_ctx("sub-a"), "Rey Apps", role="rey_loader")
        assert first.handle().role == "configured_role"
        assert second.handle().role == "rey_loader"
        assert own.handle().role == "user_a"
        assert [source() for _, source in opened] == [credential, credential, credential]
        assert USER_RECORD["username"] == "configured_role"

    def test_refresh_and_withdraw_cover_every_requested_role(self, opened: Any) -> None:
        owner = ConnectionOwner()
        owner.present("sub-a", _credential("user_a"))
        owner.present("sub-b", _credential("user_b"))
        first = owner.resolve(_ctx("sub-a"), "Rey Apps", role="configured_role")
        second = owner.resolve(_ctx("sub-a"), "Rey Apps", role="rey_loader")
        other = owner.resolve(_ctx("sub-b"), "Rey Apps", role="rey_loader")
        handles = [first.handle(), second.handle(), other.handle()]
        refreshed = _credential("user_a", token="refreshed")
        owner.present("sub-a", refreshed)
        assert all(source() is refreshed for _, source in opened[:2])

        assert owner.withdraw("sub-a") == 2
        assert all(handle.closed for handle in handles[:2])
        assert not handles[2].closed
        assert other.handle() is handles[2]

    def test_saved_credentials_cannot_be_used_for_a_requested_user_role(self, opened: Any) -> None:
        owner = ConnectionOwner()
        owner.resolve(_ctx(), "control")
        with pytest.raises(ConfigError, match="only to a signed-in-user"):
            owner.resolve(_ctx("sub-a"), "control", role="configured_role")
        assert opened == []

    def test_an_empty_explicit_role_does_not_fall_back_to_the_record(self, opened: Any) -> None:
        with pytest.raises(ConfigError, match="nonempty role name"):
            ConnectionOwner().resolve(_ctx("sub-a"), "Rey Apps", role="")

    def test_the_automation_context_is_unchanged(self, opened: Any) -> None:
        owner = ConnectionOwner()

        with_user = owner.resolve(_ctx("sub-a"), "control")
        without_user = owner.resolve(_ctx(), "control")
        without_user.handle()

        assert with_user is without_user
        assert opened == [("control", None)]


class TestThereIsNoFallback:
    def test_a_context_naming_no_user_is_refused(self, opened: Any) -> None:
        with pytest.raises(ConfigError, match="names no signed-in user"):
            ConnectionOwner().resolve(_ctx(), "Rey Apps")

    def test_a_user_with_no_credential_presented_is_refused(self, opened: Any) -> None:
        connection = ConnectionOwner().resolve(_ctx("sub-a"), "Rey Apps")

        with pytest.raises(ConfigError, match="no database credential is presented"):
            connection.handle()
        assert opened == []


class TestTheConnectionEndsWithItsCredential:
    def test_a_handle_opened_with_an_expired_token_is_closed_and_reopened(
            self, opened: Any) -> None:
        owner = ConnectionOwner()
        owner.present("sub-a", _credential("user_a", expires_in=-1))
        connection = owner.resolve(_ctx("sub-a"), "Rey Apps")
        first = connection.handle()
        owner.present("sub-a", _credential("user_a", token="refreshed"))

        second = connection.handle()

        assert first.closed and second is not first
        assert len(opened) == 2

    def test_a_handle_whose_token_is_current_is_reused(self, opened: Any) -> None:
        owner = ConnectionOwner()
        owner.present("sub-a", _credential("user_a"))
        connection = owner.resolve(_ctx("sub-a"), "Rey Apps")

        assert connection.handle() is connection.handle()
        assert len(opened) == 1

    def test_withdraw_ends_that_users_connections_only(self, opened: Any) -> None:
        owner = ConnectionOwner()
        owner.present("sub-a", _credential("user_a"))
        owner.present("sub-b", _credential("user_b"))
        admin = owner.resolve(_ctx("sub-a"), "Rey Apps")
        developer = owner.resolve(_ctx("sub-b"), "Rey Apps")
        admin_handle, developer_handle = admin.handle(), developer.handle()

        assert owner.withdraw("sub-a") == 1

        assert admin_handle.closed and not developer_handle.closed
        with pytest.raises(ConfigError, match="no database credential is presented"):
            owner.resolve(_ctx("sub-a"), "Rey Apps").handle()
        assert developer.handle() is developer_handle


class TestTheCredentialKeepsItsToken:
    def test_nothing_about_the_token_is_in_the_repr(self) -> None:
        credential = _credential("user_a", token="secret-token-value")

        assert "secret-token-value" not in repr(credential)
        assert not any("token" in name and not name.startswith("_") for name in dir(credential)
                       if not callable(getattr(credential, name)))

    def test_an_incomplete_credential_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="needs an issuer, a client and a token"):
            UserCredential(login="user_a", issuer=ISSUER, client_id="rey_bff", token="",
                            expires_at=time.time() + 60)

    def test_a_credential_needs_no_login_name(self) -> None:
        credential = UserCredential(login="", issuer=ISSUER, client_id="rey_bff", token="t",
                                    expires_at=time.time() + 60)

        assert credential.login == ""


class TestThePostgresOpener:
    def test_it_logs_in_as_the_role_with_no_password_over_tls(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, Any] = {}
        monkeypatch.setattr("rey_lib.db._sqlalchemy.open_connection",
                            lambda *args, **kwargs: seen.update(kwargs) or "handle")
        credential = _credential("user_a")

        assert postgres_utils.get_connection(SimpleNamespace(**USER_RECORD),
                                             credential=lambda: credential) == "handle"

        assert seen["username"] == "configured_role" and seen["password"] is None
        assert seen["connect_args"] == {"sslmode": "require", "oauth_issuer": DISCOVERY,
                                        "oauth_client_id": "rey_bff"}
        assert callable(seen["presenting"])

    def test_it_executes_as_the_records_role_never_as_the_person(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, Any] = {}
        monkeypatch.setattr("rey_lib.db._sqlalchemy.open_connection",
                            lambda *args, **kwargs: seen.update(kwargs) or "handle")

        for person in ("user_a", "user_b"):
            postgres_utils.get_connection(SimpleNamespace(**USER_RECORD),
                                          credential=lambda: _credential(person))
            assert seen["username"] == "configured_role" and seen["password"] is None

    def test_a_record_naming_no_role_is_refused(self) -> None:
        record = {key: value for key, value in USER_RECORD.items() if key != "username"}

        with pytest.raises(ConfigError, match="the governed role it executes as"):
            postgres_utils.get_connection(SimpleNamespace(**record),
                                          credential=lambda: _credential("user_a"))

    def test_an_explicit_role_works_without_a_record_username(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen: dict[str, Any] = {}
        monkeypatch.setattr("rey_lib.db._sqlalchemy.open_connection",
                            lambda *args, **kwargs: seen.update(kwargs) or "handle")
        record = {key: value for key, value in USER_RECORD.items() if key != "username"}
        owner = ConnectionOwner()
        owner.present("sub-a", _credential("user_a", token="opaque-human-token"))
        ctx = _ctx("sub-a")
        ctx.connections = [SimpleNamespace(**record)]
        for role in ("configured_role", "rey_loader"):
            conn = owner.resolve(ctx, "Rey Apps", role=role)
            assert conn.handle() == "handle"
            assert seen["username"] == role and seen["password"] is None
            assert seen["connect_args"]["sslmode"] == "require"
        assert "username" not in record

    def test_authorization_refusal_comes_from_the_database(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from unittest.mock import Mock
        opened = Mock(side_effect=OperationalError("connect", {}, Exception("role not authorized")))
        monkeypatch.setattr("rey_lib.db._sqlalchemy.open_connection", opened)
        credential = _credential("user_a", token="opaque-token-not-decoded-by-rey")
        with pytest.raises(DatabaseError, match="as 'rey_loader'"):
            postgres_utils.get_connection(SimpleNamespace(**USER_RECORD),
                                          credential=lambda: credential, role="rey_loader")
        assert opened.call_args.kwargs["username"] == "rey_loader"

    def test_a_provider_that_authenticates_no_user_is_refused_the_credential(self) -> None:
        record = SimpleNamespace(name="local", provider="duckdb", database=":memory:")

        with pytest.raises(ConfigError, match="does not authenticate signed-in users"):
            DBAdapter().get_connection(record, credential=lambda: _credential("user_a"))


class TestEveryPhysicalConnectPresentsTheCurrentToken:
    @pytest.fixture
    def server(self) -> Any:
        one = OAuthServer()
        yield one
        one.close()

    def _open(self, server: OAuthServer, current: list[UserCredential]) -> None:
        with pytest.raises(OperationalError):
            open_connection("postgres", "postgresql+psycopg", username=current[0].login,
                            password=None, host="127.0.0.1", port=server.port,
                            database="rey_apps",
                            connect_args={"sslmode": "disable", "gssencmode": "disable",
                                          "connect_timeout": 5,
                                          "oauth_issuer": DISCOVERY,
                                          "oauth_client_id": current[0].client_id},
                            presenting=lambda: oauth_bearer_hook().presenting(
                                current[0].access_token()))

    def test_sqlalchemy_connects_presenting_the_credentials_token(self, server: Any) -> None:
        current = [_credential("user_a", token="token-of-user-a")]

        self._open(server, current)

        assert [(user, _bearer(answer)) for user, answer in server.answers] == [
            ("user_a", "token-of-user-a")]


class TestTheRuleIsDatabaseIndependent:
    """ConnectionOwner decides which connections require the signed-in user; adapters implement."""

    def test_the_owner_decides_from_the_records_declaration(self, opened: Any) -> None:
        owner = ConnectionOwner()
        owner.present("sub-a", _credential("user_a"))

        assert owner.resolve(_ctx("sub-a"), "Rey Apps").requires_signed_in_user
        assert not owner.resolve(_ctx("sub-a"), "control").requires_signed_in_user

    def test_an_adapter_that_cannot_authenticate_the_user_fails_explicitly(self) -> None:
        record = SimpleNamespace(name="local", provider="duckdb", database=":memory:",
                                 authentication=SimpleNamespace(type="signed_in_user"))
        ctx = SimpleNamespace(config_path="/installations/console/installation.yaml",
                              connections=[record], database_identity="sub-a")
        owner = ConnectionOwner()
        owner.present("sub-a", _credential("user_a"))
        connection = owner.resolve(ctx, "local")

        with pytest.raises(ConfigError, match="does not authenticate signed-in users"):
            connection.handle()
        assert not connection.is_open

    def test_the_connection_owner_names_no_database_mechanism(self) -> None:
        source = Path(connection_module.__file__).read_text(encoding="utf-8")

        assert "oauth" not in source.lower()
        assert "authenticates_signed_in_user" not in source


class TestTheDatabaseExplorerReadsAsEachConnectionAuthenticates:
    """#1626: each connection authenticates as its definition declares; none is refused."""

    def test_a_saved_login_connection_is_read_with_its_saved_login(
            self, opened: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("rey_lib.tree.database.DatabaseSchema.list",
                            lambda handle, named: [])
        monkeypatch.setattr(connection_module, "_OWNER", ConnectionOwner())
        connection_module._OWNER.present("sub-a", _credential("user_a"))

        assert connection_snapshot(_ctx("sub-a"), "control") == {"catalogs": [], "schemas": []}
        # Opened with its configured login: no signed-in user's credential is presented.
        assert opened == [("control", None)]

    def test_the_signed_in_users_connection_is_read(
            self, opened: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("rey_lib.tree.database.DatabaseSchema.list",
                            lambda handle, named: [])
        monkeypatch.setattr(connection_module, "_OWNER", ConnectionOwner())
        connection_module._OWNER.present("sub-a", _credential("user_a"))

        assert connection_snapshot(_ctx("sub-a"), "Rey Apps") == {
            "catalogs": [], "schemas": []}
        assert [source().login for _, source in opened] == ["user_a"]


class TestStartupChecksEveryOtherConnection:
    def test_build_connections_skips_signed_in_user_connections_without_a_user(
            self, opened: Any) -> None:
        built = connection_module.build_connections(_ctx())

        assert sorted(built) == ["control"]
        assert opened == []

    def test_build_connections_includes_them_for_a_signed_in_user(self, opened: Any) -> None:
        built = connection_module.build_connections(_ctx("sub-a"))

        assert sorted(built) == ["Rey Apps", "control"]


class TestTheLoginIsTheUsersAuthorizedRole:
    """#1617: a signed-in connection logs in as the user's own authorized database role."""

    def test_the_users_one_role_is_the_login_not_the_records_username(self, opened: Any) -> None:
        owner = ConnectionOwner()
        owner.present("sub-a", _credential("rey_llm_developer"))

        assert owner.resolve(_ctx("sub-a"), "Rey Apps").handle().role == "rey_llm_developer"
        assert USER_RECORD["username"] != "rey_llm_developer"

    @pytest.mark.parametrize("roles", [(), ("rey_admin", "rey_developer")],
                             ids=["none", "several"])
    def test_no_role_or_several_is_refused_and_none_chosen(self, opened: Any,
                                                          roles: tuple[str, ...]) -> None:
        owner = ConnectionOwner()
        owner.present("sub-a", UserCredential(login="u", issuer=ISSUER, client_id="rey_bff",
                                              token="t", expires_at=time.time() + 300,
                                              database_roles=roles))
        connection = owner.resolve(_ctx("sub-a"), "Rey Apps")

        with pytest.raises(ConfigError, match="database role"):
            connection.handle()
        assert opened == []

    def test_the_roles_travel_to_a_launched_application(self) -> None:
        carried = UserCredential.from_channel_form(
            _credential("rey_llm_developer").channel_form())

        assert carried.database_roles == ("rey_llm_developer",)
