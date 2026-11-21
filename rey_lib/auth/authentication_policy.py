"""What an authentication must satisfy (#1527).

An ``AuthenticationPolicy`` owns the requirements a client's authentication is
held to. It declares one today: the PKCE method, and the only method it accepts
is ``S256``. Nonce validation is not a policy choice -- it is OIDC protocol
behaviour that :class:`rey_lib.auth.identity_provider.IdentityProvider` always
performs -- so it is not configurable here.
"""

from __future__ import annotations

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

    Raises:
        ConfigError: When the name is blank or the PKCE method is not ``S256``.
    """

    __slots__ = ("_name", "_pkce")

    def __init__(self, *, name: str, pkce: str) -> None:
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
