"""An authenticated browser session (#1528).

An ``AuthenticatedSession`` is what a completed login produces: who
authenticated (the ID token's ``sub`` and ``iss``), through which provider and
client, and the lifetimes its policy gives it. It carries no provider token --
the ID token is validated and discarded when the session is made, and the
access token is never kept.

Its identity is an opaque, unguessable id. The id is what a browser holds; the
session itself never leaves the server. Nothing about it -- the id, the subject
-- appears in its representation, so logging a session exposes neither.

It owns its own expiry rule and nothing else. Two limits, independent of each
other: idle (time since it was last used) and absolute (time since it was
made). Either one ends it. Use resets the idle limit and never moves the
absolute one. Creation, lookup, revocation and the registry they share are
:class:`rey_lib.auth.owner.AuthenticationOwner`'s.
"""

from __future__ import annotations

import secrets

from rey_lib.auth.authentication_policy import AuthenticationPolicy

__all__ = ["AuthenticatedSession"]

#: Bytes of randomness behind a session id: unguessable rather than sequential.
_ID_BYTES = 32


class AuthenticatedSession:
    """One authenticated browser session, held by the authentication owner.

    Args:
        client: The identity provider client the login went through.
        provider: The identity provider that authenticated the subject.
        issuer: The validated ID token's ``iss``.
        subject: The validated ID token's ``sub``.
        policy: The policy whose lifetimes this session lives by.
        now: The owner's clock reading at creation.
    """

    __slots__ = ("_id", "_client", "_provider", "_issuer", "_subject",
                 "_idle", "_max", "_created", "_last_used")

    def __init__(
        self,
        *,
        client: str,
        provider: str,
        issuer: str,
        subject: str,
        policy: AuthenticationPolicy,
        now: float,
    ) -> None:
        self._id = secrets.token_urlsafe(_ID_BYTES)
        self._client = client
        self._provider = provider
        self._issuer = issuer
        self._subject = subject
        self._idle = policy.session_idle_seconds
        self._max = policy.session_max_seconds
        self._created = now
        self._last_used = now

    def __repr__(self) -> str:
        return f"<AuthenticatedSession client={self._client} provider={self._provider}>"

    @property
    def id(self) -> str:
        """The opaque identity a browser holds for this session."""
        return self._id

    @property
    def client(self) -> str:
        """The identity provider client the login went through."""
        return self._client

    @property
    def provider(self) -> str:
        """The identity provider that authenticated the subject."""
        return self._provider

    @property
    def issuer(self) -> str:
        """The issuer that authenticated the subject."""
        return self._issuer

    @property
    def subject(self) -> str:
        """Who authenticated, as the issuer identifies them."""
        return self._subject

    @property
    def max_seconds(self) -> int:
        """The absolute lifetime this session was given."""
        return self._max

    def expired(self, now: float) -> bool:
        """Whether either limit has been reached at ``now``."""
        return (now - self._last_used >= self._idle) or (now - self._created >= self._max)

    def touch(self, now: float) -> None:
        """Record a use: the idle limit restarts, the absolute one does not move."""
        self._last_used = now
