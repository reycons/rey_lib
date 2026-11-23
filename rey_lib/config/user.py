"""User: Rey's application-level user record and configuration.

config.user_and_connection_domain_objects.

One domain object over three tables: ``config.user`` (the record),
``config.user_identity`` (the external identities a user signs in with) and
``config.user_settings`` (Rey-specific settings), read as one row of
``config.user_vw`` and written through the governed ``config.p_user_*``
procedures, always through the shared Control's named methods and on the
signed-in user's own connection, which the database authorizes by its grants.
No SQL here, no table is written directly.

A User consumes an identity that was already validated. It does not sign
anyone in, validate or refresh a token, or administer an identity provider:
AuthenticationOwner, IdentityProvider and IdentityProviderClient own that. An
external identity is the pair the provider vouched for -- its issuer
(``identity_provider``) and its stable subject (``external_user_id``) -- never
a login name; one pair belongs to at most one Rey user, which the database
enforces.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from rey_lib.errors.error_utils import ConfigError

__all__ = ["User"]


class User:
    """One Rey user: its record, its external identities and its settings.

    Built from one ``config.user_vw`` row, as Control answers it. Immutable: an
    operation that changes the user answers the stored user it produced.

    Raises:
        ConfigError: When the row carries no user id or username.
    """

    __slots__ = ("_row",)

    def __init__(self, row: Mapping[str, Any]) -> None:
        if not isinstance(row, Mapping) or not row.get("user_id") or not row.get("username"):
            raise ConfigError("A Rey user needs its stored row (user_id and username).")
        self._row = dict(row)

    def __repr__(self) -> str:
        return f"<User {self.user_id} {self.username}>"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, User) and other._row == self._row

    def __hash__(self) -> int:
        return hash(self.user_id)

    # -- reading ----------------------------------------------------------------

    @classmethod
    def get(cls, control: Any, connection: Any, user_id: int) -> Optional["User"]:
        """The user ``user_id``, or None where there is none."""
        row = control.user_row(connection, int(user_id))
        return cls(row) if row else None

    @classmethod
    def list(cls, control: Any, connection: Any) -> tuple["User", ...]:
        """Every Rey user, by username."""
        return tuple(cls(row) for row in control.user_rows(connection))

    @classmethod
    def find(cls, control: Any, connection: Any, identity_provider: str,
             external_user_id: str) -> Optional["User"]:
        """The user a validated external identity belongs to, or None.

        Raises:
            ConfigError: When the provider or the external user id is empty.
        """
        provider, external = _identity(identity_provider, external_user_id)
        row = control.user_row_for_identity(connection, provider, external)
        return cls(row) if row else None

    # -- creating ---------------------------------------------------------------

    @classmethod
    def create(cls, control: Any, connection: Any, *, username: str, identity_provider: str,
               external_user_id: str, display_name: Optional[str] = None,
               email: Optional[str] = None) -> "User":
        """A new Rey user, with the external identity it signs in with and empty settings.

        The database refuses a second user for an identity that already has one.

        Raises:
            ConfigError: When the username, provider or external user id is empty.
        """
        if not str(username or "").strip():
            raise ConfigError("A Rey user needs a username.")
        provider, external = _identity(identity_provider, external_user_id)
        return cls(control.create_user(connection, str(username), display_name, email,
                                       provider, external))

    @classmethod
    def for_identity(cls, control: Any, connection: Any, *, identity_provider: str,
                     external_user_id: str,
                     username: str, display_name: Optional[str] = None,
                     email: Optional[str] = None) -> "User":
        """The user an authenticated identity belongs to, created once where there is none.

        Found first, so an identity that already has its Rey user never makes a
        second one.
        """
        found = cls.find(control, connection, identity_provider, external_user_id)
        if found is not None:
            return found
        return cls.create(control, connection, username=username, identity_provider=identity_provider,
                          external_user_id=external_user_id, display_name=display_name,
                          email=email)

    # -- identities and settings ------------------------------------------------

    def associate_identity(self, control: Any, connection: Any, identity_provider: str,
                           external_user_id: str) -> "User":
        """This user with another validated external identity; the stored user."""
        provider, external = _identity(identity_provider, external_user_id)
        return User(control.add_user_identity(connection, self.user_id, provider, external))

    def remove_identity(self, control: Any, connection: Any, user_identity_id: int) -> "User":
        """This user without one of its external identities; the stored user."""
        return User(control.remove_user_identity(connection, self.user_id,
                                                 int(user_identity_id)))

    def update_settings(self, control: Any, connection: Any,
                        values: Mapping[str, Any]) -> "User":
        """This user with ``values`` merged into its settings; keys not named are kept.

        Raises:
            ConfigError: When ``values`` is not a mapping.
        """
        if not isinstance(values, Mapping):
            raise ConfigError("User settings are updated with a mapping of values.")
        return User(control.update_user_settings(connection, self.user_id, values))

    def update(self, control: Any, connection: Any, *, username: str,
               display_name: Optional[str], email: Optional[str], is_active: bool,
               settings: Mapping[str, Any]) -> "User":
        """This user with all of its values saved as given; the stored user.

        Every value is sent and stored: the record's username, display name, email and
        active status, and the whole settings object -- each setting as the JSON value
        it is. An empty display name or email is stored as none.

        Raises:
            ConfigError: When the username is empty, the active status is not a
                boolean, or the settings are not a mapping.
        """
        if not str(username or "").strip():
            raise ConfigError("A Rey user needs a username.")
        if not isinstance(is_active, bool):
            raise ConfigError("A Rey user's active status is true or false.")
        if not isinstance(settings, Mapping):
            raise ConfigError("User settings are saved as a mapping of values.")
        return User(control.update_user(
            connection, self.user_id, str(username).strip(),
            str(display_name).strip() or None if display_name is not None else None,
            str(email).strip() or None if email is not None else None,
            is_active, dict(settings)))

    # -- the record ---------------------------------------------------------------

    @property
    def user_id(self) -> int:
        """Rey's id of this user."""
        return int(self._row["user_id"])

    @property
    def username(self) -> str:
        """This user's Rey username."""
        return str(self._row["username"])

    @property
    def display_name(self) -> Optional[str]:
        """This user's display name, if any."""
        return self._row.get("display_name")

    @property
    def email(self) -> Optional[str]:
        """This user's email, if any."""
        return self._row.get("email")

    @property
    def is_active(self) -> bool:
        """Whether this user is active."""
        return bool(self._row.get("is_active", True))

    @property
    def created_ts(self) -> Any:
        """When this user was created."""
        return self._row.get("created_ts")

    @property
    def updated_ts(self) -> Any:
        """When this user's record last changed."""
        return self._row.get("updated_ts")

    @property
    def settings(self) -> dict[str, Any]:
        """A copy of this user's Rey settings."""
        return dict(self._row.get("settings") or {})

    @property
    def identities(self) -> tuple[dict[str, Any], ...]:
        """This user's external identities.

        Each: user_identity_id, identity_provider, external_user_id.
        """
        return tuple(dict(one) for one in (self._row.get("identities") or ()))

    def has_identity(self, identity_provider: str, external_user_id: str) -> bool:
        """Whether this user signs in with that external identity."""
        return any(one.get("identity_provider") == identity_provider
                   and one.get("external_user_id") == external_user_id
                   for one in self.identities)

    def projection(self) -> dict[str, Any]:
        """This user as a surface draws it: the record, its identities and its settings."""
        return {
            "user_id": self.user_id, "username": self.username,
            "display_name": self.display_name, "email": self.email,
            "is_active": self.is_active, "created_ts": self.created_ts,
            "updated_ts": self.updated_ts, "settings": self.settings,
            "identities": list(self.identities),
        }


def _identity(identity_provider: str, external_user_id: str) -> tuple[str, str]:
    """The external identity, both parts present.

    Raises:
        ConfigError: When either is empty.
    """
    provider = str(identity_provider or "").strip()
    external = str(external_user_id or "").strip()
    if not provider or not external:
        raise ConfigError("An external identity needs its identity provider and external user id.")
    return provider, external
