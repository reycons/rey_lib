"""A governed reference to a credential: a declaration, never a value (#1532).

A ``SecretReference`` says where a credential is kept -- its *source* and a
*locator* within that source -- and who declared it. It validates that the
declaration is complete and well formed. It does not retrieve, cache or hold a
credential, and it makes no operating-system call: resolving a reference is
:class:`rey_lib.secrets.secret_resolver.SecretResolver`'s act alone.

Two sources exist, each declared explicitly::

    {source: env, name: <env declaration name>}
    {source: credential_store, service: <service>, account: <account>}

The estate's existing governed spellings are read into the same object, so no
configuration has to change to be resolved through it:

    env.<name>          the env source, located by env declaration name
    key_env: <VARIABLE> (an encrypt transform's key) the env source, located by
                        the environment variable's own name

There is no other spelling and no fallback from one source to another.
"""

from __future__ import annotations

from typing import Any, Mapping

from rey_lib.config.env_reference import ENV_REFERENCE_PREFIX as _ENV_PREFIX
from rey_lib.errors.error_utils import ConfigError

__all__ = ["SecretReference"]

#: How an encrypt transform has always named its key's environment variable.
_KEY_ENV = "key_env"

#: The two ways an env secret is located: by env declaration, or by variable.
_BY_DECLARATION = "declaration"
_BY_VARIABLE = "variable"


def _field(declaration: Any, name: str) -> Any:
    """One field of a declaration, whether a mapping or a Namespace."""
    if isinstance(declaration, Mapping):
        return declaration.get(name)
    return getattr(declaration, name, None)


def _text(value: Any) -> str:
    """A declared field as stripped text; empty when absent."""
    return str(value or "").strip()


class SecretReference:
    """Where one credential is kept, and who declared it.

    Identity is (source, locator, owner): two references are the same reference
    when all three agree.

    Args:
        source: ``env`` or ``credential_store``.
        owner: What declares this reference -- for example ``identity provider
            client 'rey_bff'`` -- so a refusal says where configuration is wrong.
        name: For ``env``: the env declaration name.
        variable: For ``env``, instead of ``name``: the environment variable itself,
            as an encrypt transform's ``key_env`` declares it.
        service: For ``credential_store``: the service the credential is filed under.
        account: For ``credential_store``: the account within that service.

    Raises:
        ConfigError: When the source is unknown, the owner is blank, or the locator
            for the source is incomplete or ambiguous.
    """

    ENV = "env"
    CREDENTIAL_STORE = "credential_store"
    SOURCES = (ENV, CREDENTIAL_STORE)

    __slots__ = ("_source", "_locator", "_owner")

    def __init__(
        self, *, source: str, owner: str, name: str | None = None,
        variable: str | None = None, service: str | None = None,
        account: str | None = None,
    ) -> None:
        self._owner = _text(owner)
        if not self._owner:
            raise ConfigError("A secret reference must name what declares it.")
        self._source = _text(source)
        if self._source == self.ENV:
            locator = self._env_locator(_text(name), _text(variable))
        elif self._source == self.CREDENTIAL_STORE:
            locator = (_text(service), _text(account))
            if not all(locator):
                raise ConfigError(
                    f"{self._owner}: a credential_store secret needs its service and account."
                )
        else:
            raise ConfigError(
                f"{self._owner}: a secret's source must be one of "
                f"{', '.join(self.SOURCES)}; found {self._source or 'none'}."
            )
        self._locator = locator

    def _env_locator(self, name: str, variable: str) -> tuple[str, str]:
        """An env secret's locator: exactly one of declaration name or variable."""
        if bool(name) == bool(variable):
            raise ConfigError(
                f"{self._owner}: an env secret needs exactly one of its declaration name "
                "or its variable."
            )
        return (_BY_DECLARATION, name) if name else (_BY_VARIABLE, variable)

    # -- reading a declaration ------------------------------------------------

    @staticmethod
    def is_declaration(value: Any) -> bool:
        """Whether ``value`` is written as a secret reference (any governed spelling)."""
        if isinstance(value, str):
            return value.startswith(_ENV_PREFIX)
        if value is None or isinstance(value, (int, float, bool)):
            return False
        return _field(value, "source") is not None or _field(value, _KEY_ENV) is not None

    @classmethod
    def from_declaration(cls, declaration: Any, *, owner: str) -> "SecretReference":
        """The reference a configuration declaration states.

        Accepts the mapping form (``{source: ..., ...}``), the string form
        ``env.<name>``, and a mapping carrying ``key_env`` (an encrypt
        transform's key). A literal value written where a reference belongs is
        refused: a credential is never configuration.

        Raises:
            ConfigError: When the declaration is not a reference, or is incomplete.
        """
        if isinstance(declaration, str):
            if not declaration.startswith(_ENV_PREFIX):
                raise ConfigError(
                    f"{owner}: a credential must be declared as a secret reference "
                    "(source env or credential_store), never as a value."
                )
            return cls(source=cls.ENV, owner=owner, name=declaration[len(_ENV_PREFIX):])
        if not cls.is_declaration(declaration):
            raise ConfigError(f"{owner}: no secret reference is declared.")
        if _field(declaration, "source") is None:
            return cls(source=cls.ENV, owner=owner, variable=_field(declaration, _KEY_ENV))
        return cls(
            source=_field(declaration, "source"), owner=owner,
            name=_field(declaration, "name"), variable=_field(declaration, "variable"),
            service=_field(declaration, "service"), account=_field(declaration, "account"),
        )

    # -- identity -------------------------------------------------------------

    @property
    def source(self) -> str:
        """``env`` or ``credential_store``."""
        return self._source

    @property
    def owner(self) -> str:
        """What declares this reference."""
        return self._owner

    @property
    def name(self) -> str | None:
        """The env declaration name; None when located otherwise."""
        if self._source == self.ENV and self._locator[0] == _BY_DECLARATION:
            return self._locator[1]
        return None

    @property
    def variable(self) -> str | None:
        """The environment variable an env secret names directly; None otherwise."""
        if self._source == self.ENV and self._locator[0] == _BY_VARIABLE:
            return self._locator[1]
        return None

    @property
    def service(self) -> str | None:
        """The credential-store service; None for another source."""
        return self._locator[0] if self._source == self.CREDENTIAL_STORE else None

    @property
    def account(self) -> str | None:
        """The credential-store account; None for another source."""
        return self._locator[1] if self._source == self.CREDENTIAL_STORE else None

    @property
    def locator(self) -> tuple[str, ...]:
        """Where within its source the credential is kept."""
        return self._locator

    def describe(self) -> str:
        """The reference as text for messages: source and locator, never a value."""
        if self._source == self.ENV:
            where = self._locator[1] if self.name else f"${self._locator[1]}"
            return f"{self._source}:{where}"
        return f"{self._source}:{'/'.join(self._locator)}"

    def __repr__(self) -> str:
        return f"<SecretReference {self.describe()} owner={self._owner!r}>"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SecretReference):
            return NotImplemented
        return (self._source, self._locator, self._owner) == (
            other._source, other._locator, other._owner)

    def __hash__(self) -> int:
        return hash((self._source, self._locator, self._owner))
