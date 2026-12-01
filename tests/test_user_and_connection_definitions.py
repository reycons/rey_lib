"""User and the user-managed Connection definitions (config.user_and_connection_domain_objects).

Control is a stand-in answering exactly the governed routines' contract: rows of
config.user_vw and config.connection_vw, the procedures' stored rows, one Rey user per
external identity, merged settings, and for connections the two procedures (#1617):
config.p_connection_get -- every definition in the installation, no user filter yet --
and config.p_connection_save -- new (owned by the requesting user) or the owner's change. Every
routine runs on the signed-in user's own connection, handed in; the stand-in knows
the requesting user only from that session, as the database knows it from
system_user ('oauth:<sub>') -- never from a caller-supplied id. What is proved is
the objects and the resolution through ConnectionOwner, not the SQL -- the owner
script's gates and the live sessions prove that.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Mapping, Optional

import pytest

from rey_lib.config.user import User
from rey_lib.db import connection as connection_module
from rey_lib.db.connection import (
    DATABASE_IDENTITY_ATTR, SIGNED_IN_USER, Connection, ConnectionOwner,
)
from rey_lib.db.user_credential import UserCredential
from rey_lib.errors.error_utils import ConfigError, DatabaseError

ISSUER = "https://127.0.0.1/realms/rey"
INSTALLATION_ID = 7
#: The one binding user-managed definitions are read through (config.p_connection_get, #1617).
READ = "get_config_connections"
_IDENTITY_UNIQUE = "unique violation: uq_user_identity_identity_provider_external_user_id"

#: The installation's system connection (a saved login) and Control's.
DECLARED = SimpleNamespace(name="rey_apps", provider="postgres", host="localhost", port=5432,
                           database="rey_apps", username="rey_user",
                           password="env.REY_APPS_PASSWORD")
#: The installation's one declared signed-in-user connection: the connection a
#: user-managed definition is looked up on, named by its declaration.
SIGNED_IN = SimpleNamespace(name="rey_apps_signed_in", provider="postgres", host="127.0.0.1",
                            port=5432, database="rey_apps", username="rey_admin",
                            authentication=SimpleNamespace(type=SIGNED_IN_USER))


class Session:
    """A signed-in PostgreSQL session stand-in: its handle names the authenticated subject."""

    def __init__(self, subject: str) -> None:
        self._subject = subject

    def handle(self) -> SimpleNamespace:
        return SimpleNamespace(subject=self._subject)


class StandInControl:
    """The config routines' contract, in memory. Nothing is printed or emitted."""

    def __init__(self, bindings: frozenset[str] | None = None) -> None:
        self.users: dict[int, dict[str, Any]] = {}
        self.identities: dict[int, dict[str, Any]] = {}
        self.settings: dict[int, dict[str, Any]] = {}
        self.connections: dict[int, dict[str, Any]] = {}
        self.ids = iter(range(1, 10_000))
        self.bindings = bindings
        self.asked: list[str] = []
        self.during_lookup: Any = None

    # -- the map ----------------------------------------------------------------
    def binds(self, action_name: str) -> bool:
        return self.bindings is None or action_name in self.bindings

    # -- config.f_requesting_user_id: the session's authenticated identity -------
    def _requesting(self, connection: Any) -> int:
        subject = str(getattr(connection.handle(), "subject", "") or "")
        if not subject:
            raise DatabaseError("User configuration is reached only by a signed-in (OAuth) session")
        users = {one["user_id"] for one in self.identities.values()
                 if one["external_user_id"] == subject}
        if not users:
            raise DatabaseError("No Rey user holds the signed-in identity")
        if len(users) > 1:
            raise DatabaseError("The signed-in identity belongs to more than one Rey user")
        return next(iter(users))

    # -- config.user_vw -----------------------------------------------------------
    def _user_vw(self, user_id: int) -> dict[str, Any]:
        return {**self.users[user_id], "settings": dict(self.settings.get(user_id, {})),
                "identities": [dict(one) for one in self.identities.values()
                               if one["user_id"] == user_id]}

    def user_row(self, connection: Any, user_id: int) -> Optional[dict[str, Any]]:
        connection.handle()
        self.asked.append("get_user")
        return self._user_vw(user_id) if user_id in self.users else None

    def user_rows(self, connection: Any) -> list[dict[str, Any]]:
        connection.handle()
        self.asked.append("list_users")
        return [self._user_vw(user_id) for user_id in sorted(
            self.users, key=lambda one: (self.users[one]["username"], one))]

    def connection_owner_for_identity(self, issuer: str, subject: str) -> Optional[dict[str, Any]]:
        return self.user_row_for_identity(Session(subject), issuer, subject)

    def user_row_for_identity(self, connection: Any, identity_provider: str,
                              external_user_id: str) -> Optional[dict[str, Any]]:
        connection.handle()
        self.asked.append("find_user")
        for one in self.identities.values():
            pair = (one["identity_provider"], one["external_user_id"])
            if pair == (identity_provider, external_user_id):
                return self._user_vw(one["user_id"])
        return None

    def _identity(self, user_id: int, provider: str, external: str) -> None:
        if user_id not in self.users:
            raise DatabaseError("foreign key violation: no such user")
        if any((one["identity_provider"], one["external_user_id"]) == (provider, external)
               for one in self.identities.values()):
            raise DatabaseError(_IDENTITY_UNIQUE)
        identity_id = next(self.ids)
        self.identities[identity_id] = {"user_identity_id": identity_id, "user_id": user_id,
                                        "identity_provider": provider, "external_user_id": external}

    def create_user(self, connection: Any, username: str, display_name: Optional[str],
                    email: Optional[str], identity_provider: str,
                    external_user_id: str) -> dict[str, Any]:
        connection.handle()
        self.asked.append("create_user")
        wanted = (identity_provider, external_user_id)
        if any((one["identity_provider"], one["external_user_id"]) == wanted
               for one in self.identities.values()):
            raise DatabaseError(_IDENTITY_UNIQUE)
        user_id = next(self.ids)
        self.users[user_id] = {"user_id": user_id, "username": username,
                               "display_name": display_name, "email": email, "is_active": True}
        self._identity(user_id, identity_provider, external_user_id)
        self.settings[user_id] = {}
        return self._user_vw(user_id)

    def add_user_identity(self, connection: Any, user_id: int, identity_provider: str,
                          external_user_id: str) -> dict[str, Any]:
        connection.handle()
        self._identity(user_id, identity_provider, external_user_id)
        return self._user_vw(user_id)

    def remove_user_identity(self, connection: Any, user_id: int,
                             user_identity_id: int) -> dict[str, Any]:
        connection.handle()
        one = self.identities.get(user_identity_id)
        if one is None or one["user_id"] != user_id:
            raise DatabaseError("The user holds no such external identity")
        del self.identities[user_identity_id]
        return self._user_vw(user_id)

    def update_user_settings(self, connection: Any, user_id: int,
                             settings: Mapping[str, Any]) -> dict[str, Any]:
        connection.handle()
        self.settings[user_id] = {**self.settings.get(user_id, {}), **dict(settings)}
        return self._user_vw(user_id)

    def update_user(self, connection: Any, user_id: int, username: str,
                    display_name: Optional[str], email: Optional[str], is_active: bool,
                    settings: Mapping[str, Any]) -> dict[str, Any]:
        """config.p_user_upd's contract: every value saved as sent; the stored row."""
        connection.handle()
        self.asked.append("update_user")
        if user_id not in self.users:
            raise DatabaseError("No such Rey user")
        self.users[user_id] = {**self.users[user_id], "username": username,
                               "display_name": display_name, "email": email,
                               "is_active": is_active}
        self.settings[user_id] = dict(settings)
        return self._user_vw(user_id)

    # -- config.p_connection_get (#1617): the installation's available connections -----
    def _installation_rows(self) -> list[dict[str, Any]]:
        """Every definition in the installation, by name then id: no user filter yet."""
        if self.during_lookup is not None:
            self.during_lookup()
        return [dict(row) for row in sorted(self.connections.values(),
                                            key=lambda one: (one["name"], one["connection_id"]))
                if row["installation_id"] == INSTALLATION_ID]

    def config_connection_rows(self, connection: Any) -> list[dict[str, Any]]:
        """The read on the signed-in user's own connection."""
        connection.handle()
        self.asked.append(f"{READ}:session")
        return self._installation_rows()

    def config_connection_list(self) -> list[dict[str, Any]]:
        """The bootstrap read on Control's own connection (#1605): no session."""
        self.asked.append(f"{READ}:control")
        return self._installation_rows()

    # -- config.p_connection_save (#1617): new (no id) or the owner's change ----------
    def save_config_connection(self, connection: Any,
                               values: Mapping[str, Any]) -> dict[str, Any]:
        requesting = self._requesting(connection)
        values = dict(values)
        connection_id = values.pop("connection_id")
        if connection_id is not None:
            row = self._owned(connection, connection_id)
            if values.get("name") is None:
                row["visibility"] = values["visibility"]
                return dict(row)
            # llm, display_name, show_in_tree, notes and provider_configuration NULL keep the
            # stored value (#1615, #1624, #1627, #1629, #1628); no authentication mode leaves
            # the stored authentication unchanged (#1628).
            kept = ("llm", "display_name", "show_in_tree", "notes", "provider_configuration")
            authentication = ("auth_mode", "username", "credential_ref")
            row.update({key: value for key, value in values.items()
                        if not (key in kept and value is None)
                        and not (key in authentication and values.get("auth_mode") is None)})
            return dict(row)
        if any(row["installation_id"] == INSTALLATION_ID
               and row["owner_user_id"] == requesting
               and row["name"] == values["name"] for row in self.connections.values()):
            raise DatabaseError("unique violation: uq_connection_installation_owner_name")
        connection_id = next(self.ids)
        self.connections[connection_id] = {"connection_id": connection_id,
                                           "installation_id": INSTALLATION_ID,
                                           "owner_user_id": requesting,
                                           **values, "llm": bool(values.get("llm")),
                                           "show_in_tree": bool(values.get("show_in_tree")),
                                           "provider_configuration":
                                               dict(values.get("provider_configuration") or {})}
        return dict(self.connections[connection_id])

    def _owned(self, connection: Any, connection_id: int) -> dict[str, Any]:
        requesting = self._requesting(connection)
        row = self.connections.get(connection_id)
        if row is None:
            raise DatabaseError("No such connection")
        if row["owner_user_id"] != requesting:
            raise DatabaseError("Only the connection's owner can change it")
        return row

    def delete_config_connection(self, connection: Any, connection_id: int) -> dict[str, Any]:
        self._owned(connection, connection_id)
        return self.connections.pop(connection_id)


@pytest.fixture
def control() -> StandInControl:
    return StandInControl()


ADMIN = Session("sub-admin")
DEVELOPER = Session("sub-dev")


def _user(control: StandInControl, subject: str, username: str = "rey_admin") -> User:
    return User.create(control, ADMIN, username=username, identity_provider=ISSUER,
                       external_user_id=subject)


# -- User -------------------------------------------------------------------------------

class TestUser:
    def test_creation_and_reading_by_id(self, control: StandInControl) -> None:
        created = User.create(control, ADMIN, username="rey_admin",
                              display_name="Rey Administrator",
                              identity_provider=ISSUER, external_user_id="sub-admin")

        assert created.username == "rey_admin" and created.display_name == "Rey Administrator"
        assert created.settings == {} and created.is_active
        assert User.get(control, ADMIN, created.user_id) == created
        assert User.get(control, ADMIN, 999_999) is None

    def test_every_user_is_listed_by_username(self, control: StandInControl) -> None:
        admin = _user(control, "sub-admin")
        developer = _user(control, "sub-dev", "rey_developer")

        assert User.list(control, ADMIN) == (admin, developer)
        assert User.list(StandInControl(), ADMIN) == ()

    def test_resolution_by_external_identity(self, control: StandInControl) -> None:
        created = _user(control, "sub-admin")

        assert User.find(control, ADMIN, ISSUER, "sub-admin") == created
        assert User.find(control, ADMIN, ISSUER, "sub-nobody") is None
        # The login name is never the external id: only the stable subject finds the user.
        assert User.find(control, ADMIN, ISSUER, "rey_admin") is None

    def test_one_user_may_hold_more_than_one_external_identity(
            self, control: StandInControl) -> None:
        user = _user(control, "sub-admin").associate_identity(
            control, ADMIN, "https://other/issuer", "sub-x")

        assert len(user.identities) == 2
        assert User.find(control, ADMIN, "https://other/issuer", "sub-x") == user
        assert user.has_identity(ISSUER, "sub-admin")

    def test_an_external_identity_belongs_to_one_user_only(self, control: StandInControl) -> None:
        first = _user(control, "sub-admin")
        with pytest.raises(DatabaseError, match="unique"):
            _user(control, "sub-admin", username="someone_else")
        with pytest.raises(DatabaseError, match="unique"):
            _user(control, "sub-dev", username="rey_developer").associate_identity(
                control, ADMIN, ISSUER, "sub-admin")
        assert User.find(control, ADMIN, ISSUER, "sub-admin") == first

    def test_for_identity_finds_before_it_creates(self, control: StandInControl) -> None:
        first = User.for_identity(control, ADMIN, identity_provider=ISSUER,
                                  external_user_id="sub-admin", username="rey_admin")
        again = User.for_identity(control, ADMIN, identity_provider=ISSUER,
                                  external_user_id="sub-admin", username="rey_admin")

        assert again == first
        assert control.asked.count("create_user") == 1

    def test_identity_associations_are_maintained(self, control: StandInControl) -> None:
        user = _user(control, "sub-admin").associate_identity(
            control, ADMIN, "https://other/issuer", "sub-x")
        other = next(one for one in user.identities if one["external_user_id"] == "sub-x")

        kept = user.remove_identity(control, ADMIN, other["user_identity_id"])
        assert [one["external_user_id"] for one in kept.identities] == ["sub-admin"]
        with pytest.raises(DatabaseError):
            kept.remove_identity(control, ADMIN, other["user_identity_id"])

    def test_settings_are_read_and_merged_keeping_what_is_not_named(
            self, control: StandInControl) -> None:
        user = _user(control, "sub-admin").update_settings(
            control, ADMIN, {"theme": "dark", "page": 50})
        user = user.update_settings(control, ADMIN, {"page": 100})

        assert user.settings == {"theme": "dark", "page": 100}
        assert User.get(control, ADMIN, user.user_id).settings == {"theme": "dark", "page": 100}
        with pytest.raises(ConfigError):
            user.update_settings(control, ADMIN, ["not", "a", "mapping"])  # type: ignore[arg-type]

    def test_a_save_stores_every_value_with_settings_types_kept(
            self, control: StandInControl) -> None:
        user = _user(control, "sub-admin").update_settings(control, ADMIN, {"old": 1})
        settings = {"page": 50, "wrap": True, "tabs": ["a", "b"], "grid": {"rows": 20},
                    "theme": "dark"}

        saved = user.update(control, ADMIN, username=" rey_admin_2 ", display_name="Admin",
                            email="", is_active=False, settings=settings)

        assert (saved.username, saved.display_name, saved.email, saved.is_active) == (
            "rey_admin_2", "Admin", None, False)
        # The whole object, as sent: each value keeps its JSON type; nothing is merged.
        assert saved.settings == settings
        assert User.get(control, ADMIN, user.user_id) == saved
        assert [one["external_user_id"] for one in saved.identities] == ["sub-admin"]

    @pytest.mark.parametrize("values", [
        {"username": " ", "display_name": None, "email": None, "is_active": True, "settings": {}},
        {"username": "a", "display_name": None, "email": None, "is_active": "yes", "settings": {}},
        {"username": "a", "display_name": None, "email": None, "is_active": True, "settings": []},
    ], ids=["empty-username", "active-not-boolean", "settings-not-a-mapping"])
    def test_a_save_refuses_what_the_user_cannot_be(self, control: StandInControl,
                                                    values: dict[str, Any]) -> None:
        user = _user(control, "sub-admin")
        with pytest.raises(ConfigError):
            user.update(control, ADMIN, **values)
        assert "update_user" not in control.asked

    def test_referential_integrity_is_the_database_s(self, control: StandInControl) -> None:
        stray = User({"user_id": 424242, "username": "nobody"})
        with pytest.raises(DatabaseError, match="foreign key"):
            stray.associate_identity(control, ADMIN, ISSUER, "sub-stray")

    def test_an_identity_needs_both_parts_and_a_user_needs_a_name(
            self, control: StandInControl) -> None:
        with pytest.raises(ConfigError):
            User.find(control, ADMIN, "", "sub")
        with pytest.raises(ConfigError):
            User.create(control, ADMIN, username=" ", identity_provider=ISSUER,
                        external_user_id="s")

    def test_user_does_not_authenticate(self) -> None:
        names = {name for name in dir(User) if not name.startswith("_")}
        assert not names & {"login", "authenticate", "validate_token", "refresh", "sign_in"}


# -- Connection definitions ------------------------------------------------------------

def _defined(control: StandInControl, session: Session, name: str,
             **values: Any) -> dict[str, Any]:
    fields = {"provider": "postgres", "host": "127.0.0.1", "database_name": "rey_apps",
              "auth_mode": SIGNED_IN_USER, **values}
    return Connection.save(control, session, name=name, **fields)


class TestConnectionDefinitions:
    def test_creation_and_reading_by_id(self, control: StandInControl) -> None:
        owner = _user(control, "sub-admin")
        row = _defined(control, ADMIN, "warehouse", port=5432, username="rey_admin")

        assert row["owner_user_id"] == owner.user_id
        found = Connection.definition(control, ADMIN, row["connection_id"])
        assert found["name"] == "warehouse"

    def test_the_owner_is_the_session_s_user_never_a_supplied_id(
            self, control: StandInControl) -> None:
        _user(control, "sub-admin")
        developer = _user(control, "sub-dev", "rey_developer")

        row = _defined(control, DEVELOPER, "mine")
        assert row["owner_user_id"] == developer.user_id
        supplied: dict[str, Any] = {"owner_user_id": 1}
        with pytest.raises(TypeError):
            Connection.save(control, DEVELOPER, name="x", provider="postgres", host="h",
                            database_name="d", auth_mode=SIGNED_IN_USER, **supplied)

    def test_a_save_without_a_rey_user_or_oauth_identity_is_refused(
            self, control: StandInControl) -> None:
        _user(control, "sub-admin")
        with pytest.raises(DatabaseError, match="No Rey user"):
            _defined(control, Session("sub-unknown"), "warehouse")
        with pytest.raises(DatabaseError, match="signed-in"):
            _defined(control, Session(""), "warehouse")

    def test_a_subject_held_by_more_than_one_user_is_refused(
            self, control: StandInControl) -> None:
        _user(control, "sub-admin")
        User.create(control, ADMIN, username="elsewhere", identity_provider="https://other/issuer",
                    external_user_id="sub-admin")
        with pytest.raises(DatabaseError, match="more than one"):
            _defined(control, ADMIN, "warehouse")

    def test_the_read_answers_every_definition_until_the_procedure_filters(
            self, control: StandInControl) -> None:
        _user(control, "sub-admin"), _user(control, "sub-dev", "rey_developer")
        private = _defined(control, ADMIN, "mine")
        _defined(control, ADMIN, "shared", visibility="shared")

        assert [row["name"] for row in Connection.available(control, ADMIN)] == ["mine", "shared"]
        assert [row["name"] for row in Connection.available(control, DEVELOPER)] == [
            "mine", "shared"]
        assert Connection.definition(control, DEVELOPER, private["connection_id"])["name"] == "mine"
        assert Connection.definition(control, DEVELOPER, 999_999) is None

    def test_the_owner_updates_authentication_and_visibility(self, control: StandInControl) -> None:
        _user(control, "sub-admin"), _user(control, "sub-dev", "rey_developer")
        row = _defined(control, ADMIN, "warehouse")

        changed = Connection.save(control, ADMIN, connection_id=row["connection_id"],
                                  name="warehouse", provider="postgres", host="127.0.0.1",
                                  database_name="rey_apps", auth_mode="saved_credentials",
                                  username="reader", credential_ref="env.WAREHOUSE_PASSWORD",
                                  visibility="shared")
        assert (changed["connection_id"], changed["auth_mode"], changed["visibility"]) == (
            row["connection_id"], "saved_credentials", "shared")
        with pytest.raises(DatabaseError, match="owner"):
            Connection.save(control, DEVELOPER, connection_id=row["connection_id"],
                            name="x", provider="postgres", host="h", database_name="d",
                            auth_mode=SIGNED_IN_USER)

    def test_only_the_owner_deletes(self, control: StandInControl) -> None:
        _user(control, "sub-admin"), _user(control, "sub-dev", "rey_developer")
        row = _defined(control, ADMIN, "warehouse", visibility="shared")

        with pytest.raises(DatabaseError, match="owner"):
            Connection.delete(control, DEVELOPER, row["connection_id"])
        deleted = Connection.delete(control, ADMIN, row["connection_id"])
        assert deleted["name"] == "warehouse"
        assert Connection.available(control, ADMIN) == []

    def test_an_unknown_authentication_mode_is_refused(self, control: StandInControl) -> None:
        _user(control, "sub-admin")
        with pytest.raises(ConfigError, match="signed_in_user"):
            _defined(control, ADMIN, "warehouse", auth_mode="password")

    def test_records_have_a_declared_connection_s_shape(self) -> None:
        signed_in = Connection.record_of({"name": "w", "provider": "postgres", "host": "h",
                                          "port": 5432, "database_name": "d",
                                          "auth_mode": SIGNED_IN_USER, "username": "rey_admin"})
        saved = Connection.record_of({"name": "w", "provider": "postgres", "host": "h",
                                      "port": None, "database_name": "d",
                                      "auth_mode": "saved_credentials", "username": "reader",
                                      "credential_ref": "env.WAREHOUSE_PASSWORD"})

        assert (signed_in.authentication.type, signed_in.username, signed_in.database) == (
            SIGNED_IN_USER, "rey_admin", "d")
        assert not hasattr(signed_in, "password")
        assert (saved.username, saved.password) == ("reader", "env.WAREHOUSE_PASSWORD")
        assert not hasattr(saved, "port") and not hasattr(saved, "authentication")

    def test_llm_is_false_at_creation_unless_stated_and_an_update_keeps_it(
            self, control: StandInControl) -> None:
        """#1615: an update that states no llm never changes who a model may query through."""
        _user(control, "sub-admin")
        plain = _defined(control, ADMIN, "warehouse")
        offered = _defined(control, ADMIN, "reader", llm=True)
        assert (plain["llm"], offered["llm"]) == (False, True)

        unrelated = {"name": "reader", "provider": "postgres", "host": "127.0.0.1",
                     "database_name": "rey_apps", "auth_mode": SIGNED_IN_USER,
                     "visibility": "shared"}
        kept = Connection.save(control, ADMIN, connection_id=offered["connection_id"],
                               **unrelated)
        assert kept["llm"] is True
        cleared = Connection.save(control, ADMIN, connection_id=offered["connection_id"],
                                  **unrelated, llm=False)
        assert cleared["llm"] is False

    def test_a_record_carries_the_definition_s_llm(self) -> None:
        """#1615: Connection.llm asks a database-backed record what it asks a declared one."""
        row = {"name": "w", "provider": "postgres", "host": "h", "port": 5432,
               "database_name": "d", "auth_mode": "saved_credentials", "username": "reader",
               "credential_ref": "env.WAREHOUSE_PASSWORD"}

        assert Connection.record_of({**row, "llm": True}).llm is True
        assert Connection.record_of({**row, "llm": False}).llm is False
        assert Connection.record_of(row).llm is False

    def test_a_display_name_is_saved_kept_by_an_update_that_states_none_and_changed(
            self, control: StandInControl) -> None:
        """#1624: display_name travels through the save as llm does."""
        _user(control, "sub-admin")
        values = {"name": "reader", "provider": "postgres", "host": "127.0.0.1",
                  "database_name": "rey_apps", "auth_mode": SIGNED_IN_USER, "visibility": "shared"}
        made = Connection.save(control, ADMIN, **values, display_name="Reader")
        assert made["display_name"] == "Reader"

        kept = Connection.save(control, ADMIN, connection_id=made["connection_id"], **values)
        assert kept["display_name"] == "Reader"
        changed = Connection.save(control, ADMIN, connection_id=made["connection_id"],
                                  **values, display_name="Rey Reader")
        assert changed["display_name"] == "Rey Reader"

    def test_a_record_carries_the_definition_s_display_name(self) -> None:
        """#1624: Connection.display_name asks a definition what it asks a declared record."""
        from types import SimpleNamespace

        row = {"name": "w", "provider": "postgres", "host": "h", "port": 5432,
               "database_name": "d", "auth_mode": "saved_credentials", "username": "reader",
               "credential_ref": "env.WAREHOUSE_PASSWORD"}

        assert Connection(Connection.record_of(
            {**row, "display_name": "Warehouse"})).display_name == "Warehouse"
        assert Connection(Connection.record_of(row)).display_name is None
        declared = SimpleNamespace(name="rey_apps_signed_in", provider="postgres",
                                   display_name="Rey Apps")
        assert Connection(declared).display_name == "Rey Apps"
        assert Connection({"name": "plain", "provider": "postgres"}).display_name is None

    def test_provider_configuration_and_no_login_are_saved_and_kept(
            self, control: StandInControl) -> None:
        """#1628: the save maintains the whole definition, a connection without a login too."""
        _user(control, "sub-admin")
        declared = {"base_url": "https://api.example.test/", "timeout_seconds": 30,
                    "auth": {"header": "X-Token", "value": "env.EXAMPLE_TOKEN"}}
        made = Connection.save(control, ADMIN, name="api", provider="http",
                               provider_configuration=declared)
        assert (made["provider_configuration"], made.get("auth_mode"), made["host"]) == (
            declared, None, None)

        kept = Connection.save(control, ADMIN, connection_id=made["connection_id"],
                               name="api", provider="http", notes="the PermID-like endpoint")
        assert kept["provider_configuration"] == declared and kept.get("auth_mode") is None

        signed_in = Connection.save(control, ADMIN, name="warehouse", provider="postgres",
                                    host="127.0.0.1", database_name="rey_apps",
                                    auth_mode=SIGNED_IN_USER, username="rey_admin")
        unchanged = Connection.save(control, ADMIN, connection_id=signed_in["connection_id"],
                                    name="warehouse", provider="postgres", host="127.0.0.1",
                                    database_name="rey_apps", display_name="Warehouse")
        assert (unchanged["auth_mode"], unchanged["username"]) == (SIGNED_IN_USER, "rey_admin")
        assert unchanged["provider_configuration"] == {}

    def test_a_definition_without_a_login_is_the_record_its_declaration_was(self) -> None:
        """#1628: the moved non-bootstrap connections resolve exactly as their YAML did."""
        from rey_lib.web_utils import HttpConnection

        bigquery = Connection.record_of({
            "name": "bigquery_public", "provider": "bigquery", "host": None, "port": None,
            "database_name": "samples", "auth_mode": None, "show_in_tree": True,
            "provider_configuration": {"project": "bigquery-public-data",
                                       "execution_project": "cccdemo-492820",
                                       "maximum_bytes_billed": 1073741824}})
        assert vars(bigquery) == {
            "name": "bigquery_public", "provider": "bigquery", "database": "samples",
            "project": "bigquery-public-data", "execution_project": "cccdemo-492820",
            "maximum_bytes_billed": 1073741824, "llm": False, "show_in_tree": True}

        duckdb = Connection.record_of({
            "name": "file_reader", "provider": "duckdb", "host": None, "port": None,
            "database_name": ":memory:", "auth_mode": None, "provider_configuration": {}})
        assert (duckdb.database, hasattr(duckdb, "host"), hasattr(duckdb, "username")) == (
            ":memory:", False, False)

        permid = Connection.record_of({
            "name": "permid", "provider": "http", "host": None, "port": None,
            "database_name": None, "auth_mode": None,
            "provider_configuration": {
                "base_url": "https://api-eit.refinitiv.com/permid/",
                "auth": {"header": "X-AG-Access-Token", "value": "env.PERMID_ACCESS_TOKEN"},
                "headers": {"Accept": "application/json"}, "timeout_seconds": 30}})
        assert not hasattr(permid, "password") and not hasattr(permid, "database")
        endpoint = HttpConnection(permid)
        assert (endpoint.name, endpoint.provider, endpoint.show_in_tree) == (
            "permid", "http", False)

    def test_show_in_tree_is_false_at_creation_unless_stated_and_an_update_keeps_it(
            self, control: StandInControl) -> None:
        """#1627: show_in_tree travels through the save as llm does."""
        _user(control, "sub-admin")
        values = {"name": "reader", "provider": "postgres", "host": "127.0.0.1",
                  "database_name": "rey_apps", "auth_mode": SIGNED_IN_USER, "visibility": "shared"}
        internal = Connection.save(control, ADMIN, **values)
        assert internal["show_in_tree"] is False

        shown = Connection.save(control, ADMIN, connection_id=internal["connection_id"],
                                **values, show_in_tree=True)
        assert shown["show_in_tree"] is True
        kept = Connection.save(control, ADMIN, connection_id=internal["connection_id"], **values)
        assert kept["show_in_tree"] is True

    def test_notes_are_saved_kept_by_an_update_that_states_none_and_changed(
            self, control: StandInControl) -> None:
        """#1629: notes travel through the save as display_name does."""
        _user(control, "sub-admin")
        values = {"name": "reader", "provider": "postgres", "host": "127.0.0.1",
                  "database_name": "rey_apps", "auth_mode": SIGNED_IN_USER, "visibility": "shared"}
        made = Connection.save(control, ADMIN, **values, notes="Browsing; signs in as the user.")
        assert made["notes"] == "Browsing; signs in as the user."

        kept = Connection.save(control, ADMIN, connection_id=made["connection_id"], **values)
        assert kept["notes"] == "Browsing; signs in as the user."
        changed = Connection.save(control, ADMIN, connection_id=made["connection_id"],
                                  **values, notes="Reads only.")
        assert changed["notes"] == "Reads only."

    def test_a_record_carries_the_definition_s_show_in_tree(self) -> None:
        """#1627: Connection.show_in_tree asks a definition what it asks a declared record."""
        from types import SimpleNamespace

        row = {"name": "w", "provider": "postgres", "host": "h", "port": 5432,
               "database_name": "d", "auth_mode": "saved_credentials", "username": "reader",
               "credential_ref": "env.WAREHOUSE_PASSWORD"}

        assert Connection(Connection.record_of({**row, "show_in_tree": True})).show_in_tree is True
        assert Connection(Connection.record_of(row)).show_in_tree is False
        declared = SimpleNamespace(name="rey_apps_signed_in", provider="postgres",
                                   show_in_tree=True)
        assert Connection(declared).show_in_tree is True
        assert Connection({"name": "control", "provider": "postgres"}).show_in_tree is False

    def test_a_projection_carries_no_credential_reference(self) -> None:
        projected = Connection.projection_of({
            "name": "w",
            "credential_ref": "env.SECRET_REF",
            "provider_configuration": {"auth": {"value": "fixture"}},
        })
        assert projected == {"name": "w"}


# -- resolution through ConnectionOwner ------------------------------------------------

def _ctx(control: Any, identity: str = "",
         connections: tuple[Any, ...] = (DECLARED, SIGNED_IN)) -> SimpleNamespace:
    ctx = SimpleNamespace(config_path="installation-under-test", connections=list(connections),
                          shared_control=control)
    if identity:
        setattr(ctx, DATABASE_IDENTITY_ATTR, identity)
    return ctx


def _present(owner: ConnectionOwner, identity: str, subject: str,
             database_roles: tuple[str, ...] = ("rey_admin",)) -> UserCredential:
    # The user's authorized database role travels with the credential (#1617).
    credential = UserCredential(login="whoever", issuer=ISSUER, client_id="rey_bff",
                                token="opaque-token-not-for-display", expires_at=9e9,
                                subject=subject, database_roles=database_roles)
    owner.present(identity, credential)
    return credential


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, Any, Any]]:
    """Every handle asked for: its record, the credential source and the requested role.

    A handle opened with a user's credential names that credential's subject, as
    PostgreSQL's system_user names the session's authenticated identity.
    """
    calls: list[tuple[Any, Any, Any]] = []

    def get_connection(config: Any, *, ctx: Any = None, credential: Any = None,
                       role: Any = None) -> object:
        calls.append((config, credential, role))
        return SimpleNamespace(subject=credential().subject if credential else "")

    monkeypatch.setattr(connection_module._db, "get_connection", get_connection)
    return calls


def _opened_as(opened: list, name: str) -> list[tuple[Any, Any, Any]]:
    return [call for call in opened if call[0].name == name]


class TestResolution:
    def test_a_declared_system_connection_answers_first_and_unchanged(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "rey_apps")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")

        held = owner.resolve(_ctx(control, "identity-a"), "rey_apps")
        held.handle()
        assert opened[0][0] is DECLARED
        assert f"{READ}:session" not in control.asked

    def test_the_lookup_runs_on_the_user_s_own_configuration_connection(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "warehouse")
        owner = ConnectionOwner()
        credential = _present(owner, "identity-a", "sub-admin")

        owner.resolve(_ctx(control, "identity-a"), "warehouse")
        (record, source, _role), = _opened_as(opened, "rey_apps_signed_in")
        assert record is SIGNED_IN and source() is credential
        assert _opened_as(opened, "rey_apps") == []

    def test_a_signed_in_definition_opens_with_the_user_s_own_credential(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "warehouse", username="rey_admin")
        owner = ConnectionOwner()
        credential = _present(owner, "identity-a", "sub-admin")

        connection = owner.resolve(_ctx(control, "identity-a"), "warehouse")
        connection.handle()
        (record, source, _role), = _opened_as(opened, "warehouse")
        assert record.authentication.type == SIGNED_IN_USER and record.username == "rey_admin"
        assert source() is credential
        # Held: the same user naming it again gets the same connection.
        assert owner.resolve(_ctx(control, "identity-a"), "warehouse") is connection

    def test_a_shared_signed_in_definition_serves_each_user_independently(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin"), _user(control, "sub-dev", "rey_developer")
        _defined(control, ADMIN, "shared", visibility="shared")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        _present(owner, "identity-b", "sub-dev")

        mine = owner.resolve(_ctx(control, "identity-a"), "shared")
        theirs = owner.resolve(_ctx(control, "identity-b"), "shared")
        assert mine is not theirs

    def test_a_saved_credentials_definition_opens_its_configured_login(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "reporting", auth_mode="saved_credentials",
                 username="reader", credential_ref="env.REPORTING_PASSWORD")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")

        connection = owner.resolve(_ctx(control, "identity-a"), "reporting")
        connection.handle()
        (record, source, _role), = _opened_as(opened, "reporting")
        assert (record.username, record.password, source) == (
            "reader", "env.REPORTING_PASSWORD", None)
        assert owner.resolve(_ctx(control, "identity-a"), "reporting") is connection

    def test_a_signed_in_user_resolves_what_the_read_answers(self, control: StandInControl,
                                                             opened: list) -> None:
        _user(control, "sub-admin"), _user(control, "sub-dev", "rey_developer")
        _defined(control, ADMIN, "mine")
        owner = ConnectionOwner()
        _present(owner, "identity-b", "sub-dev")

        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(_ctx(control, "identity-b"), "mine")

    def test_an_ambiguous_name_is_refused_never_chosen(self, control: StandInControl,
                                                      opened: list) -> None:
        _user(control, "sub-admin"), _user(control, "sub-dev", "rey_developer")
        _defined(control, ADMIN, "shared", visibility="shared")
        _defined(control, DEVELOPER, "shared", visibility="shared")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")

        with pytest.raises(ConfigError, match="more than one"):
            owner.resolve(_ctx(control, "identity-a"), "shared")
        assert _opened_as(opened, "shared") == []

    def test_without_the_binding_nothing_is_looked_up(self, opened: list) -> None:
        unbound = StandInControl(bindings=frozenset())
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")

        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(_ctx(unbound, "identity-a"), "warehouse")
        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(_ctx(unbound), "warehouse")
        assert unbound.asked == []

    def test_a_user_without_a_configuration_connection_cannot_resolve_definitions(
            self, control: StandInControl, opened: list) -> None:
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")

        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(_ctx(control, "identity-a", connections=(DECLARED,)), "warehouse")
        assert control.asked == [f"{READ}:control"]

    def test_two_configuration_connections_are_refused_never_chosen(
            self, control: StandInControl, opened: list) -> None:
        second = SimpleNamespace(**{**vars(SIGNED_IN), "name": "rey_apps_signed_in_2"})
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")

        with pytest.raises(ConfigError, match="more than one signed-in-user connection"):
            owner.resolve(_ctx(control, "identity-a",
                               connections=(DECLARED, SIGNED_IN, second)), "warehouse")
        assert control.asked == []

    def test_a_lookup_never_resolves_through_itself(self, control: StandInControl,
                                                   opened: list) -> None:
        _user(control, "sub-admin")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        nested: list[Any] = []
        control.during_lookup = lambda: nested.append(owner._defined(
            _ctx(control, "identity-a"), "control", "identity-a"))

        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(_ctx(control, "identity-a"), "warehouse")
        assert nested == [None]

    def test_aliases_still_translate_first(self, control: StandInControl, opened: list) -> None:
        owner = ConnectionOwner()
        ctx = _ctx(control)
        setattr(ctx, connection_module.CONNECTION_ALIASES_ATTR, {"control": "rey_apps"})

        owner.resolve(ctx, "control").handle()
        assert opened[0][0] is DECLARED

    def test_withdrawal_ends_the_user_s_signed_in_connections(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "warehouse")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        owner.resolve(_ctx(control, "identity-a"), "warehouse")

        # The configuration connection the lookup ran on, and the definition's.
        assert owner.withdraw("identity-a") == 2


# -- the credential carries the validated subject ---------------------------------------

class TestBootstrapResolution:
    """#1605: before anyone signs in, definitions are read on Control's own connection.

    Only shared definitions resolve there; a signed-in user keeps the user read.
    """

    def test_bootstrap_closes_before_control_starts_the_batch(self, monkeypatch) -> None:
        from rey_lib.control import Control

        owner = ConnectionOwner()
        monkeypatch.setattr(connection_module, "_OWNER", owner)
        installation = SimpleNamespace(name="test", installation_id=None)
        installation.attach_installation_id = lambda value: setattr(installation, "installation_id", value)
        ctx = SimpleNamespace(
            installation=installation,
            control=SimpleNamespace(connection="control", procedure_map="control"),
            connections=[SimpleNamespace(name="bootstrap", provider="postgres")],
            procedure_maps=[SimpleNamespace(name="control")],
        )
        seen = []

        def invoke(_self, action, handle):
            def call(_handle, _values, _run_log, *, run_ctx):
                seen.append((action, handle))
                if action == "resolve_installation":
                    return {"outputs": {"installation_id": INSTALLATION_ID}}
                if action == "get_config_connections":
                    assert run_ctx.installation_id == INSTALLATION_ID
                    return {"outputs": {"config_connections": [{
                        "connection_id": 1, "name": "control", "provider": "postgres",
                        "visibility": "private", "auth_mode": "saved_credentials",
                        "username": "rey_control_logger", "credential_ref": "env.CONTROL_PASSWORD",
                    }]}}
                return {"rows": [{"o_batch_id": 10, "o_batch_step_id": 20}]}
            return SimpleNamespace(call=call)

        monkeypatch.setattr(Connection, "handle", lambda conn: conn.name)
        monkeypatch.setattr(Connection, "close", lambda conn: seen.append(("close", conn.name)))
        monkeypatch.setattr(Control, "_procedure", invoke)

        control = Control(ctx)

        assert control.connection.name == "control"
        assert seen == [
            ("resolve_installation", "bootstrap"),
            ("get_config_connections", "bootstrap"),
            ("close", "bootstrap"),
            ("start_batch", "control"),
        ]
        for name in ("bootstrap", "control"):
            with pytest.raises(ConfigError, match="reserved"):
                owner.resolve(ctx, name)
        assert owner.available(ctx) == {}

    def test_loader_actions_use_data_engine_and_batch_actions_keep_control(self, monkeypatch) -> None:
        from rey_lib.control import Control

        control = Control.__new__(Control)
        control._ctx = SimpleNamespace()
        control._database_control = True
        control.connection = SimpleNamespace(handle=lambda: "control")
        monkeypatch.setattr(
            ConnectionOwner, "configured_consumer",
            lambda _owner, _ctx, name: SimpleNamespace(handle=lambda: name),
        )

        assert control._action_handle("save_transform_target", required=True) == "data_engine"
        assert control._action_handle("get_application_installations", required=True) == "data_engine"
        assert control._action_handle("get_workflow", required=True) == "data_engine"
        assert control._action_handle("get_object_map_claims", required=True) == "data_engine"
        assert control._action_handle("get_map_layout", required=True) == "data_engine"
        assert control._action_handle("save_map_layout", required=True) == "data_engine"
        assert control._action_handle("start_batch", required=True) == "control"
        assert control._action_handle("write_run_log_record", required=True) == "control"

    def test_a_shared_definition_resolves_without_a_signed_in_user(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "reporting", visibility="shared", auth_mode="saved_credentials",
                 username="reader", credential_ref="env.REPORTING_PASSWORD")
        owner = ConnectionOwner()

        connection = owner.resolve(_ctx(control), "reporting")
        connection.handle()
        (record, source, _role), = _opened_as(opened, "reporting")
        assert (record.username, record.password, source) == (
            "reader", "env.REPORTING_PASSWORD", None)
        assert f"{READ}:control" in control.asked
        assert f"{READ}:session" not in control.asked
        # Read on Control's own connection, never the signed-in configuration connection.
        assert _opened_as(opened, "rey_apps_signed_in") == []
        # Held, as any resolved connection is.
        assert owner.resolve(_ctx(control), "reporting") is connection

    @pytest.mark.parametrize("name", ["rey_apps_signed_in", "configuration_database"])
    def test_console_resolves_its_shared_signed_in_connection(
            self, control: StandInControl, opened: list, name: str) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, name, visibility="shared")
        _user(control, "sub-dev", "rey_developer")
        _defined(control, DEVELOPER, "mine")

        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        ctx = _ctx(control, "identity-a", connections=(DECLARED,))

        resolved = owner.resolve(ctx, name)
        assert resolved.requires_signed_in_user
        assert owner.configuration_connection(ctx) is resolved
        assert f"{READ}:session" in control.asked
        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(ctx, "mine")

    def test_governed_configuration_ambiguity_is_refused_before_opening(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "first_configuration", visibility="shared")
        _defined(control, ADMIN, "second_configuration", visibility="shared")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        with pytest.raises(ConfigError, match="more than one shared signed-in-user"):
            owner.configuration_connection(_ctx(control, "identity-a", connections=(DECLARED,)))
        assert opened == []

    @pytest.mark.parametrize("visibility,auth_mode", [
        ("private", "signed_in_user"), ("restricted", "signed_in_user"),
        ("shared", "saved_credentials"),
    ])
    def test_configuration_never_substitutes_ineligible_governed_definitions(
            self, control: StandInControl, opened: list, visibility: str, auth_mode: str) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "configuration_database", visibility=visibility,
                 auth_mode=auth_mode)
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        assert owner.configuration_connection(
            _ctx(control, "identity-a", connections=(DECLARED,))) is None
        assert opened == []

    def test_declared_name_shadows_governed_configuration_candidate(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, DECLARED.name, visibility="shared")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        assert owner.configuration_connection(
            _ctx(control, "identity-a", connections=(DECLARED,))) is None
        assert opened == []

    def test_governed_configuration_requires_the_users_own_credential(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "configuration_database", visibility="shared")
        owner = ConnectionOwner()
        ctx = _ctx(control, "identity-a", connections=(DECLARED,))
        connection = owner.configuration_connection(ctx)
        assert connection.requires_signed_in_user
        with pytest.raises(ConfigError, match="no database credential"):
            connection.handle()
        assert opened == []
        credential = _present(owner, "identity-a", "sub-admin")
        assert owner.configuration_connection(ctx) is connection
        connection.handle()
        (_record, source, _role), = opened
        assert source() is credential

    @pytest.mark.parametrize("visibility", ["shared", "restricted"])
    @pytest.mark.parametrize("signed_in", [False, True])
    def test_configured_workflow_uses_saved_login_without_user_discovery(
            self, control: StandInControl, opened: list,
            monkeypatch: pytest.MonkeyPatch, visibility: str, signed_in: bool) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "reporting", visibility=visibility,
                 auth_mode="saved_credentials", username="reader",
                 credential_ref="env.REPORTING_PASSWORD")
        owner = ConnectionOwner()
        if signed_in:
            _present(owner, "identity-a", "sub-admin")
        ctx = _ctx(control, "identity-a" if signed_in else "")
        step = SimpleNamespace(initial_connection_names=frozenset({"reporting"}),
                               settings={"target": {"connection": "reporting"}})

        def refuse_user_discovery(*args: Any) -> None:
            raise AssertionError("A configured workflow must not discover user connections")

        monkeypatch.setattr(owner, "_visible_definitions", refuse_user_discovery)
        control.asked.clear()
        with connection_module.workflow_connections(ctx, step):
            connection = owner.resolve(ctx, "reporting")
            assert owner.resolve(ctx, "reporting") is connection
            assert owner.configured_consumer(ctx, "reporting") is connection
            connection.handle()
        (record, credential, role), = _opened_as(opened, "reporting")
        assert (record.username, record.password, credential, role) == (
            "reader", "env.REPORTING_PASSWORD", None, None)
        assert f"{READ}:control" in control.asked
        assert f"{READ}:session" not in control.asked
        assert _opened_as(opened, "rey_apps_signed_in") == []

    @pytest.mark.parametrize("visibility", ["private", "missing"])
    def test_unavailable_configured_workflow_connection_has_no_user_fallback(
            self, control: StandInControl, monkeypatch: pytest.MonkeyPatch,
            visibility: str) -> None:
        _user(control, "sub-admin")
        if visibility == "private":
            _defined(control, ADMIN, "reporting", visibility=visibility)
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        ctx = _ctx(control, "identity-a")
        step = SimpleNamespace(initial_connection_names=frozenset({"reporting"}),
                               settings={"target": {"connection": "reporting"}})

        def refuse_user_discovery(*args: Any) -> None:
            raise AssertionError("A configured connection must not fall back to user discovery")

        monkeypatch.setattr(owner, "_visible_definitions", refuse_user_discovery)
        with connection_module.workflow_connections(ctx, step):
            with pytest.raises(ConfigError, match="not configured"):
                owner.resolve(ctx, "reporting")

    @pytest.mark.parametrize("visibility", ["shared", "restricted"])
    @pytest.mark.parametrize("interactive_first", [False, True])
    def test_workflow_execution_keeps_configured_login_and_initiator(
            self, control: StandInControl, opened: list, tmp_path: Any,
            monkeypatch: pytest.MonkeyPatch, visibility: str,
            interactive_first: bool) -> None:
        from rey_lib.run import Run
        from tests.conftest import make_db_run_log, start_test_run
        from tests.support.workflow_runs import RecordingControl

        _user(control, "sub-admin")
        _defined(control, ADMIN, "reporting", visibility=visibility,
                 auth_mode="saved_credentials", username="reader",
                 credential_ref="env.REPORTING_PASSWORD")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        monkeypatch.setattr(connection_module, "_OWNER", owner)
        observed = []

        def execute(ctx: Any, log: Any, settings: Any, run: Any, step: Any) -> None:
            connection = connection_module.shared_connection(ctx, settings["target"]["connection"])
            connection.handle()
            observed.append((connection, getattr(ctx, DATABASE_IDENTITY_ATTR, "")))

        step = SimpleNamespace(id="publish", label="Publish", process_name="publication",
                               initial_connection_names=frozenset({"reporting"}),
                               settings={"target": {"connection": "reporting"}},
                               implementation=execute)
        identities = ("identity-a", "") if interactive_first else ("", "identity-a")
        for ordinal, identity in enumerate(identities):
            ctx = _ctx(control, identity)
            start_test_run(ctx)
            log = make_db_run_log(tmp_path / str(ordinal), run_id=ctx.run_id,
                                  run_timestamp=str(ctx.run_timestamp))
            run = Run(run_id=ctx.run_id, control=RecordingControl(),
                      subject_type="step", subject_id=step.id)
            run.log = log
            run.execute(step, ctx, sequence=1, workflow_name="same_configured_workflow")
            assert run.status == "SUCCEEDED"
            assert getattr(ctx, DATABASE_IDENTITY_ATTR, "") == identity

        assert [identity for _, identity in observed] == list(identities)
        assert observed[0][0] is observed[1][0]
        (record, credential, role), = _opened_as(opened, "reporting")
        assert (record.username, credential, role) == ("reader", None, None)
        assert _opened_as(opened, "rey_apps_signed_in") == []

    def test_restricted_is_available_only_during_the_configured_workflow_step(
            self, control: StandInControl) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "reporting", visibility="restricted",
                 auth_mode="saved_credentials", username="reader",
                 credential_ref="env.REPORTING_PASSWORD")
        owner = ConnectionOwner()
        ctx = _ctx(control)
        step = SimpleNamespace(initial_connection_names=frozenset({"reporting"}),
                               settings={"target": {"connection": "reporting"}})

        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(ctx, "reporting")
        with connection_module.workflow_connections(ctx, step):
            assert owner.resolve(ctx, "reporting").name == "reporting"
            assert "reporting" not in owner.available(ctx)
            with pytest.raises(ConfigError, match="not configured"):
                owner.resolve(_ctx(control), "reporting")
        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(ctx, "reporting")

    def test_a_private_definition_is_not_served_without_its_user(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "mine", auth_mode="saved_credentials",
                 username="reader", credential_ref="env.MINE_PASSWORD")
        owner = ConnectionOwner()

        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(_ctx(control), "mine")
        assert _opened_as(opened, "mine") == []

    def test_a_shared_signed_in_definition_still_needs_a_signed_in_user(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "shared", visibility="shared")
        owner = ConnectionOwner()

        with pytest.raises(ConfigError, match="names no signed-in user"):
            owner.resolve(_ctx(control), "shared")
        assert _opened_as(opened, "shared") == []

    def test_an_ambiguous_shared_name_is_refused_never_chosen(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin"), _user(control, "sub-dev", "rey_developer")
        _defined(control, ADMIN, "shared", visibility="shared", auth_mode="saved_credentials",
                 username="a", credential_ref="env.A_PASSWORD")
        _defined(control, DEVELOPER, "shared", visibility="shared", auth_mode="saved_credentials",
                 username="b", credential_ref="env.B_PASSWORD")
        owner = ConnectionOwner()

        with pytest.raises(ConfigError, match="more than one"):
            owner.resolve(_ctx(control), "shared")
        assert _opened_as(opened, "shared") == []

    def test_a_signed_in_user_keeps_the_user_read(self, control: StandInControl,
                                                  opened: list) -> None:
        _user(control, "sub-admin")
        _defined(control, ADMIN, "mine")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")

        owner.resolve(_ctx(control, "identity-a"), "mine")
        assert f"{READ}:session" in control.asked
        assert f"{READ}:control" not in control.asked

    def test_without_the_bootstrap_binding_nothing_is_read(self, opened: list) -> None:
        unbound = StandInControl(bindings=frozenset())
        owner = ConnectionOwner()

        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(_ctx(unbound), "reporting")
        assert unbound.asked == []

    def test_the_bootstrap_read_never_resolves_through_itself(
            self, control: StandInControl, opened: list) -> None:
        owner = ConnectionOwner()
        nested: list[Any] = []
        control.during_lookup = lambda: nested.append(owner._defined(
            _ctx(control), "control", ""))

        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(_ctx(control), "reporting")
        assert nested == [None]


class TestAvailable:
    def test_bootstrap_is_resolvable_by_control_but_hidden_from_connection_lists(self) -> None:
        bootstrap = SimpleNamespace(name="control", provider="postgres")
        ctx = _ctx(None, connections=(DECLARED, bootstrap))
        ctx.control = SimpleNamespace(connection="control")
        owner = ConnectionOwner()

        assert owner.resolve(ctx, "control").name == "control"
        assert list(owner.available(ctx)) == [DECLARED.name]

    """#1605: ConnectionOwner lists every connection a context may use -- declared, then
    user-managed by the same visibility resolve applies -- opening none of them."""

    @staticmethod
    def _saved(control: StandInControl, session: Session, name: str, **values: Any) -> None:
        _defined(control, session, name, auth_mode="saved_credentials", username="reader",
                 credential_ref="env.READER_PASSWORD", **values)

    def test_with_no_control_only_the_declared_connections_are_listed(self, opened: list) -> None:
        owner = ConnectionOwner()
        listed = owner.available(_ctx(None))
        # The signed-in record needs a user, as build_connections leaves it out.
        assert list(listed) == ["rey_apps"]
        assert opened == []

    def test_unsigned_lists_the_shared_definitions_only(self, control: StandInControl,
                                                       opened: list) -> None:
        _user(control, "sub-admin")
        self._saved(control, ADMIN, "reporting", visibility="shared")
        self._saved(control, ADMIN, "mine")
        _defined(control, ADMIN, "shared", visibility="shared")  # signed-in: needs a user
        owner = ConnectionOwner()

        listed = owner.available(_ctx(control))

        assert sorted(listed) == ["reporting", "rey_apps"]
        assert f"{READ}:control" in control.asked
        assert opened == []
        assert owner.resolve(_ctx(control), "reporting") is listed["reporting"]

    def test_a_definition_stating_llm_is_offered_to_a_model_as_a_declared_one_is(
            self, control: StandInControl, opened: list,
            monkeypatch: pytest.MonkeyPatch) -> None:
        """#1615: ai_connections asks every connection the owner enumerates one question."""
        from rey_lib.config.bootstrap import ai_connections

        _user(control, "sub-admin")
        self._saved(control, ADMIN, "reader", visibility="shared", llm=True)
        self._saved(control, ADMIN, "reporting", visibility="shared")
        self._saved(control, ADMIN, "private_reader", llm=True)
        monkeypatch.setattr(connection_module, "_OWNER", ConnectionOwner())

        # The declared rey_apps states no llm; the private definition is not listed unsigned.
        assert ai_connections(_ctx(control)) == ("reader",)
        assert opened == []

    def test_signed_in_lists_what_the_read_answers(self, control: StandInControl,
                                                   opened: list) -> None:
        _user(control, "sub-admin"), _user(control, "sub-dev", "rey_developer")
        self._saved(control, ADMIN, "admins_private")
        self._saved(control, DEVELOPER, "developers_private")
        self._saved(control, DEVELOPER, "public_one", visibility="shared")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")

        listed = owner.available(_ctx(control, "identity-a"))

        assert sorted(listed) == ["admins_private", "public_one",
                                  "rey_apps", "rey_apps_signed_in"]
        assert f"{READ}:session" in control.asked
        assert f"{READ}:control" not in control.asked
        # Only the configuration connection the read ran on is a handle; nothing listed opens.
        assert [call[0].name for call in opened] == ["rey_apps_signed_in"]

    def test_a_declared_name_wins_and_an_ambiguous_one_is_listed_as_none(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin"), _user(control, "sub-dev", "rey_developer")
        self._saved(control, ADMIN, "rey_apps", visibility="shared", host="elsewhere")
        self._saved(control, ADMIN, "twice", visibility="shared")
        self._saved(control, DEVELOPER, "twice", visibility="shared")
        owner = ConnectionOwner()

        listed = owner.available(_ctx(control))

        assert sorted(listed) == ["rey_apps"]
        assert listed["rey_apps"].config is DECLARED

    def test_build_connections_never_reads_the_configuration_database(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        self._saved(control, ADMIN, "reporting", visibility="shared")
        asked = list(control.asked)
        monkeypatched = connection_module._OWNER
        try:
            connection_module._OWNER = ConnectionOwner()
            assert list(connection_module.build_connections(_ctx(control))) == ["rey_apps"]
            assert "reporting" in connection_module.available_connections(_ctx(control))
        finally:
            connection_module._OWNER = monkeypatched
        assert control.asked[len(asked):] == [f"{READ}:control"]


class TestTheSubjectIsCarried:
    def test_through_the_channel_form(self) -> None:
        credential = UserCredential(login="rey_admin", issuer=ISSUER, client_id="rey_bff",
                                    token="opaque", expires_at=9e9, subject="sub-admin")
        carried = UserCredential.from_channel_form(credential.channel_form())

        assert (carried.subject, carried.login, carried.issuer) == (
            "sub-admin", "rey_admin", ISSUER)
        assert "opaque" not in repr(carried)

    def test_an_older_form_without_it_is_still_read(self) -> None:
        form = {"login": "rey_admin", "issuer": ISSUER, "client_id": "rey_bff", "token": "t",
                "expires_at": 9e9}
        assert UserCredential.from_channel_form(form).subject == ""


# -- a changed definition, without a restart (#1611) -----------------------------------

def _changed(control: StandInControl, row: dict[str, Any], **values: Any) -> dict[str, Any]:
    """The owner's update of ``row`` through Connection.save: every value sent."""
    fields = {key: row[key] for key in ("name", "provider", "host", "database_name", "auth_mode",
                                        "port", "visibility", "username", "credential_ref")}
    return Connection.save(control, ADMIN, connection_id=row["connection_id"],
                           **{**fields, **values})


class TestAChangedDefinitionIsServedWithoutARestart:
    def test_a_changed_login_is_opened_next_and_the_old_connection_keeps_its_work(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        row = _defined(control, ADMIN, "reporting", auth_mode="saved_credentials",
                       username="reader", credential_ref="env.REPORTING_PASSWORD")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        ctx = _ctx(control, "identity-a")
        before = owner.resolve(ctx, "reporting")
        before.handle()
        assert owner.resolve(ctx, "reporting") is before

        _changed(control, row, username="writer", credential_ref="env.WRITER_PASSWORD")
        after = owner.resolve(ctx, "reporting")
        after.handle()

        assert after is not before
        assert [(call[0].username, call[0].password) for call in _opened_as(opened, "reporting")] == [
            ("reader", "env.REPORTING_PASSWORD"), ("writer", "env.WRITER_PASSWORD")]
        # Not closed: whoever was working through it still holds its handle.
        assert before.is_open
        assert owner.resolve(ctx, "reporting") is after
        assert owner.available(ctx)["reporting"] is after

    def test_a_changed_signed_in_role_is_requested_next_with_the_user_s_own_credential(
            self, control: StandInControl, opened: list) -> None:
        _user(control, "sub-admin")
        row = _defined(control, ADMIN, "warehouse", username="rey_admin")
        owner = ConnectionOwner()
        credential = _present(owner, "identity-a", "sub-admin")
        ctx = _ctx(control, "identity-a")
        before = owner.resolve(ctx, "warehouse")
        before.handle()

        _changed(control, row, username="rey_reader")
        after = owner.resolve(ctx, "warehouse")
        after.handle()

        assert after is not before
        opened_as = _opened_as(opened, "warehouse")
        assert [call[0].username for call in opened_as] == ["rey_admin", "rey_reader"]
        assert opened_as[-1][1]() is credential
        assert owner.resolve(ctx, "warehouse") is after

    def test_a_deleted_definition_is_no_longer_served(self, control: StandInControl,
                                                       opened: list) -> None:
        _user(control, "sub-admin")
        row = _defined(control, ADMIN, "warehouse")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        ctx = _ctx(control, "identity-a")
        owner.resolve(ctx, "warehouse")

        Connection.delete(control, ADMIN, row["connection_id"])

        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(ctx, "warehouse")
        assert "warehouse" not in owner.available(ctx)

    def test_a_created_definition_is_served_at_once(self, control: StandInControl,
                                                     opened: list) -> None:
        _user(control, "sub-admin")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        ctx = _ctx(control, "identity-a")
        with pytest.raises(ConfigError, match="not configured"):
            owner.resolve(ctx, "warehouse")

        _defined(control, ADMIN, "warehouse")

        assert owner.resolve(ctx, "warehouse") is owner.available(ctx)["warehouse"]

    def test_a_declared_connection_is_held_as_before(self, control: StandInControl,
                                                     opened: list) -> None:
        _user(control, "sub-admin")
        owner = ConnectionOwner()
        _present(owner, "identity-a", "sub-admin")
        first = owner.resolve(_ctx(control, "identity-a"), "rey_apps")

        # Another context over the same installation names it: the one held answers.
        assert owner.resolve(_ctx(control, "identity-a"), "rey_apps") is first
