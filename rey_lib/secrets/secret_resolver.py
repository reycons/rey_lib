"""The one place a secret reference becomes a value (#1532).

``SecretResolver`` owns resolution and source selection. It resolves a
:class:`SecretReference` from the source the reference declares, at the moment
of use, and returns the value to that caller only:

    env               a declaration name -> the env block names the variable;
                      or the variable itself (an encrypt transform's key_env);
                      either way os.environ, read now
    credential_store  CredentialStore.get(service, account)

There is no fallback: a reference that does not resolve from its own source is
a ``ConfigError`` naming the reference and its owner -- never the value -- and
no other source is tried. Nothing is cached; a rotated credential is seen by the
next call.

It is not a configuration parser. Which configured properties are secrets is the
configuration object's to know; it chooses the call:

    resolve(reference)                  a declared reference, required
    resolve_optional(declared, owner=)  a secret field that may be empty (no
                                        credential); non-empty must be a reference
    resolve_literal_or_reference(...)   only a field that explicitly permits either
                                        an ordinary value or a reference

The resolver holds the env declarations (configuration, not secrets) and the
credential store. It never holds a context, so no consumer retains one to
resolve a credential later.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Mapping

from rey_lib.config.env_reference import declaration_map
from rey_lib.errors.error_utils import ConfigError
from rey_lib.secrets.credential_store import CredentialStore, credential_store
from rey_lib.secrets.secret_reference import SecretReference

__all__ = ["SecretResolver"]


class SecretResolver:
    """Resolves secret references from their declared source, and only from it.

    Args:
        env_declarations: Env declaration name -> environment variable name, as
            the installation's ``env`` block declares them.
        store: The credential store. None is the runtime's store, reached only
            when a credential-store reference is resolved.
    """

    __slots__ = ("_declarations", "_store", "_sources")

    def __init__(
        self, env_declarations: Mapping[str, str] | None = None, *,
        store: CredentialStore | None = None,
    ) -> None:
        self._declarations = dict(env_declarations or {})
        self._store = store
        # The closed set of sources this resolver selects between.
        self._sources: dict[str, Callable[[SecretReference], str]] = {
            SecretReference.ENV: self._from_environment,
            SecretReference.CREDENTIAL_STORE: self._from_credential_store,
        }

    def __repr__(self) -> str:
        return f"<SecretResolver env declarations={len(self._declarations)}>"

    @classmethod
    def for_context(cls, ctx: Any, *, store: CredentialStore | None = None) -> "SecretResolver":
        """The resolver for an installation context: its env block, read once."""
        return cls(declaration_map(getattr(ctx, "env", None)), store=store)

    # -- declaration checks -----------------------------------------------------

    def declares(self, reference: SecretReference) -> bool:
        """Whether this resolver can resolve ``reference`` (its declaration is complete).

        An env reference by declaration name must name a declaration this
        installation's env block makes. A reference by variable, or to the
        credential store, is complete in itself; whether a value is there is
        known only when it is resolved.
        """
        if reference.source == SecretReference.ENV and reference.name is not None:
            return reference.name in self._declarations
        return reference.source in self._sources

    def require_declared(self, reference: SecretReference) -> None:
        """Refuse a reference this installation does not declare.

        Raises:
            ConfigError: For an env reference naming no declaration.
        """
        if not self.declares(reference):
            raise ConfigError(
                f"{reference.owner}: secret {reference.describe()} is not declared in the "
                "installation's env block."
            )

    # -- resolution -------------------------------------------------------------

    def resolve(self, reference: SecretReference) -> str:
        """The credential ``reference`` names, read from its own source now.

        Raises:
            ConfigError: When the reference is undeclared, its variable is unset or
                empty, or the credential store is unusable or holds no such
                credential. The message names the reference and its owner, never a
                value, and no other source is tried.
        """
        self.require_declared(reference)
        return self._sources[reference.source](reference)

    def resolve_optional(self, declared: Any, *, owner: str) -> str | None:
        """A secret field that may be empty: None when it is; its value otherwise.

        Empty (absent, None or blank) means no credential. Anything else must be a
        declared secret reference -- a literal written in a secret field is refused.

        Raises:
            ConfigError: For a literal value, or a reference that does not resolve.
        """
        if declared is None or (isinstance(declared, str) and not declared.strip()):
            return None
        return self.resolve(SecretReference.from_declaration(declared, owner=owner))

    def resolve_literal_or_reference(self, value: Any, *, owner: str) -> Any:
        """A field that explicitly permits an ordinary value or a secret reference.

        A reference is resolved; anything else is the field's ordinary value and
        is returned unchanged. Only for fields whose configuration contract allows
        both -- a username, the Console's licence -- never for a password, an API
        key or an encryption key.

        Raises:
            ConfigError: For a reference that does not resolve.
        """
        if SecretReference.is_declaration(value):
            return self.resolve(SecretReference.from_declaration(value, owner=owner))
        return value

    def _from_environment(self, reference: SecretReference) -> str:
        """An env secret: its declared variable, or the variable it names, read now."""
        variable = reference.variable or self._declarations[str(reference.name)]
        value = os.environ.get(variable, "")
        if not value:
            raise ConfigError(
                f"{reference.owner}: environment variable '{variable}', named by secret "
                f"{reference.describe()}, is not set. Set it in the installation's "
                "environment before running this operation."
            )
        return value

    def _from_credential_store(self, reference: SecretReference) -> str:
        """A credential-store secret, from the native store."""
        store = self._store if self._store is not None else credential_store()
        try:
            return store.get(str(reference.service), str(reference.account))
        except ConfigError as exc:
            raise ConfigError(f"{reference.owner}: secret {reference.describe()}: {exc}") from exc
