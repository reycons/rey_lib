"""The signed-in user's database credential, independent of any database system (#1578).

Every interactive database connection authenticates as the actual signed-in user,
using that database system's own authentication. Keycloak is the authority for
who the user is; what it issued them -- an access token, for one login, until it
expires -- is this credential. It names no database mechanism: the adapter for
each database system turns it into that system's native authentication (for
PostgreSQL 18, an OAuth bearer token through libpq; see
``rey_lib.db.postgres_oauth``), and the database enforces its own permissions
and audits the user as itself.

The token is never exposed as an attribute and never in the representation.
:meth:`UserCredential.access_token` is for a database adapter's native
authentication only; :meth:`channel_form` for the one transport that carries it
to a launched application.
"""

from __future__ import annotations

import time
from typing import Any

from rey_lib.errors.error_utils import ConfigError

__all__ = ["UserCredential"]


class UserCredential:
    """What Keycloak issued the signed-in user, as a database connection presents it.

    Args:
        login: The user's login name, as the identity provider stated it. It is
            not a database login: a signed-in connection executes as the user's
            authorized database role (``database_roles``), and the database records
            the person from the token.
        issuer: The issuer that signed the token.
        client_id: The identity provider client the token was issued to.
        token: The access token.
        expires_at: When the token expires, in seconds since the epoch.
        subject: The stable subject (``sub``) of the validated identity -- with the
            issuer, the external identity a Rey user is found by. Empty where the
            holder was not told it.
        database_roles: The user's authorized database roles, as Keycloak assigned
            them (#1617): the role a signed-in connection logs in as. Empty where
            none was carried.
        groups: The Keycloak groups of the validated sign-in (#3283): what says whether
            the user is a person. Empty where none was carried, which says nobody is.

    Raises:
        ConfigError: When the issuer, client or token is empty.
    """

    __slots__ = ("_login", "_issuer", "_client_id", "_token", "_expires_at", "_subject",
                 "_database_roles", "_groups")

    def __init__(self, *, login: str, issuer: str, client_id: str, token: str,
                 expires_at: float, subject: str = "",
                 database_roles: tuple[str, ...] = (),
                 groups: tuple[str, ...] = ()) -> None:
        if not issuer or not client_id or not token:
            raise ConfigError("A user credential needs an issuer, a client and a token.")
        self._login = str(login)
        self._issuer = str(issuer).rstrip("/")
        self._client_id = str(client_id)
        self._token = str(token)
        self._expires_at = float(expires_at)
        self._subject = str(subject or "")
        self._database_roles = tuple(str(role) for role in database_roles if role)
        self._groups = frozenset(str(group) for group in groups if group)

    def __repr__(self) -> str:
        return f"<UserCredential login={self._login}>"

    @property
    def login(self) -> str:
        """The user's login name, as the identity provider stated it; not a database login."""
        return self._login

    @property
    def issuer(self) -> str:
        """The issuer that signed the token."""
        return self._issuer

    @property
    def client_id(self) -> str:
        """The client the token was issued to."""
        return self._client_id

    @property
    def subject(self) -> str:
        """The validated identity's stable subject (``sub``); empty when not told."""
        return self._subject

    @property
    def database_roles(self) -> tuple[str, ...]:
        """The user's authorized database roles, as Keycloak assigned them (#1617)."""
        return self._database_roles

    def is_member_of(self, group: str) -> bool:
        """Whether the validated sign-in stated membership of ``group`` (#3283)."""
        return group in self._groups

    @property
    def expires_at(self) -> float:
        """When the token expires, in seconds since the epoch."""
        return self._expires_at

    def expired(self, now: float | None = None) -> bool:
        """Whether the token has expired at ``now`` (the wall clock by default)."""
        return (time.time() if now is None else now) >= self._expires_at

    def access_token(self) -> str:
        """The access token, for a database adapter's native authentication only.

        Handed straight to the database's driver as the connection opens; never
        logged, stored, emitted or put in an environment or argument.
        """
        return self._token

    def channel_form(self) -> dict[str, Any]:
        """This credential as a launcher sends it to the application it launched.

        For that one transport only -- a channel control message the attached end
        consumes (:meth:`from_channel_form`).
        """
        return {"login": self._login, "issuer": self._issuer, "client_id": self._client_id,
                "token": self._token, "expires_at": self._expires_at,
                "subject": self._subject, "database_roles": list(self._database_roles),
                "groups": sorted(self._groups)}

    @classmethod
    def from_channel_form(cls, form: Any) -> "UserCredential":
        """The credential a launcher sent (:meth:`channel_form`).

        Raises:
            ConfigError: When ``form`` is not a complete credential.
        """
        if not isinstance(form, dict):
            raise ConfigError("The channel carried no user credential.")
        return cls(login=str(form.get("login") or ""), issuer=str(form.get("issuer") or ""),
                   client_id=str(form.get("client_id") or ""),
                   token=str(form.get("token") or ""),
                   expires_at=float(form.get("expires_at") or 0),
                   subject=str(form.get("subject") or ""),
                   database_roles=tuple(str(role) for role in (form.get("database_roles") or ())),
                   groups=tuple(str(group) for group in (form.get("groups") or ())))
