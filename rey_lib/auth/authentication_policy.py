"""What an authentication must satisfy (#1527, #1528).

An ``AuthenticationPolicy`` owns the requirements a client's authentication is
held to:

- the PKCE method, and the only method it accepts is ``S256``;
- how long what an authentication produces may live (#1528): an authenticated
  session's idle and absolute lifetimes, and how long a login may wait for its
  callback. They are the policy's, declared with it, and stated nowhere else.

Nonce validation is not a policy choice -- it is OIDC protocol behaviour that
:class:`rey_lib.auth.identity_provider.IdentityProvider` always performs -- so it
is not configurable here.
"""

from __future__ import annotations

from typing import Any

from authlib.oauth2.rfc7636 import create_s256_code_challenge

from rey_lib.errors.error_utils import ConfigError

__all__ = ["AuthenticationPolicy"]

#: The PKCE methods a policy may require. Plain PKCE sends the verifier itself
#: and protects nothing, so it is not among them.
_PKCE_METHODS = ("S256",)


class AuthenticationPolicy:
    """The requirements one or more clients' authentications are held to.

    Args:
        name: The policy's declared identity.
        pkce: The PKCE method required. ``S256`` is the only one accepted.
        session_idle_seconds: How long an authenticated session survives unused.
        session_max_seconds: How long an authenticated session survives at all,
            however much it is used.
        login_timeout_seconds: How long a login may wait for its callback.
        token_refresh_seconds: How long before its access token expires a
            session's token is refreshed (#1578); None where the policy declares
            none -- then a client held to it keeps no database credential.

    Raises:
        ConfigError: When the name is blank, the PKCE method is not ``S256``, or
            a lifetime is not a positive whole number of seconds.
    """

    __slots__ = ("_name", "_pkce", "_session_idle", "_session_max", "_login_timeout",
                 "_token_refresh")

    def __init__(
        self,
        *,
        name: str,
        pkce: str,
        session_idle_seconds: Any,
        session_max_seconds: Any,
        login_timeout_seconds: Any,
        token_refresh_seconds: Any = None,
    ) -> None:
        self._name = str(name or "").strip()
        if not self._name:
            raise ConfigError("An authentication policy is declared without a name.")
        method = str(pkce or "").strip()
        if method not in _PKCE_METHODS:
            raise ConfigError(
                f"authentication policy '{self._name}': pkce must be one of "
                f"{', '.join(_PKCE_METHODS)}; found {method or 'none'}."
            )
        self._pkce = method
        self._session_idle = self._seconds("session_idle_seconds", session_idle_seconds)
        self._session_max = self._seconds("session_max_seconds", session_max_seconds)
        self._login_timeout = self._seconds("login_timeout_seconds", login_timeout_seconds)
        self._token_refresh = (None if token_refresh_seconds is None
                               else self._seconds("token_refresh_seconds", token_refresh_seconds))

    def _seconds(self, field: str, value: Any) -> int:
        """One declared lifetime: a positive whole number of seconds, or a refusal."""
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigError(
                f"authentication policy '{self._name}': {field} must be a positive "
                f"whole number of seconds; found {value!r}."
            )
        return value

    def __repr__(self) -> str:
        return f"<AuthenticationPolicy {self._name} pkce={self._pkce}>"

    @property
    def name(self) -> str:
        """The policy's declared identity."""
        return self._name

    @property
    def pkce_method(self) -> str:
        """The PKCE ``code_challenge_method`` this policy requires."""
        return self._pkce

    def pkce_challenge(self, verifier: str) -> str:
        """The PKCE code challenge for ``verifier``, under this policy's method."""
        return str(create_s256_code_challenge(verifier))

    @property
    def session_idle_seconds(self) -> int:
        """How long an authenticated session survives unused."""
        return self._session_idle

    @property
    def session_max_seconds(self) -> int:
        """How long an authenticated session survives, however much it is used."""
        return self._session_max

    @property
    def login_timeout_seconds(self) -> int:
        """How long a login may wait for its callback."""
        return self._login_timeout

    @property
    def token_refresh_seconds(self) -> int | None:
        """How long before expiry an access token is refreshed (#1578); None for none declared."""
        return self._token_refresh
