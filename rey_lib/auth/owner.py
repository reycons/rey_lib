"""The runtime's authentication objects, held once per declared identity (#1527).

The authentication counterpart of ``rey_lib.db.connection.ConnectionOwner``. An
installation declares its authentication objects in its configuration, as it
declares its connections::

    identity_providers:         name, connection
    identity_provider_clients:  name, provider, policy, client_id, client_secret,
                                redirect_uri
    authentication_policies:    name, pkce

The installation's context is discovery: it says what is declared. This owner
turns a declared name into the object, the first time it is asked, and answers
the same object afterwards. Relationships are resolved by identity -- a client's
``provider`` and ``policy`` through this owner, a provider's ``connection``
through ``ConnectionOwner`` -- so nothing is assembled from fragments and no
attribute is defined twice.

Identity is the declaring configuration and the name within it, exactly as a
connection's is.
"""

from __future__ import annotations

from typing import Any, Callable, TypeVar

from rey_lib.auth.authentication_policy import AuthenticationPolicy
from rey_lib.auth.identity_provider import IdentityProvider
from rey_lib.auth.identity_provider_client import IdentityProviderClient
from rey_lib.db.connection import _config_identity, connection_owner
from rey_lib.errors.error_utils import ConfigError
from rey_lib.secrets import SecretReference, SecretResolver

__all__ = ["AuthenticationOwner", "authentication_owner"]

_Built = TypeVar("_Built")


def _field(record: Any, name: str) -> Any:
    """One field of a declaration, whether a Namespace or a dict."""
    if isinstance(record, dict):
        return record.get(name)
    return getattr(record, name, None)


def _declared(ctx: Any, collection: str, name: str) -> Any:
    """The one declaration named ``name`` in ``ctx.<collection>``.

    Raises:
        ConfigError: When no name is given, none is declared by that name, or the
            name is declared more than once.
    """
    if not str(name or "").strip():
        raise ConfigError(f"{collection}: no name was given.")
    records = [record for record in (getattr(ctx, collection, None) or [])
               if str(_field(record, "name") or "") == str(name)]
    if not records:
        known = sorted(str(_field(record, "name") or "")
                       for record in (getattr(ctx, collection, None) or []))
        raise ConfigError(
            f"{collection}: '{name}' is not declared. Declared: {', '.join(known) or 'none'}."
        )
    if len(records) > 1:
        raise ConfigError(f"{collection} declares '{name}' more than once.")
    return records[0]


class AuthenticationOwner:
    """Holds one object per declared authentication identity, for the runtime."""

    def __init__(self) -> None:
        """Hold nothing yet."""
        self._held: dict[tuple[str, ...], Any] = {}

    def __repr__(self) -> str:
        return f"<AuthenticationOwner {len(self._held)} held>"

    @property
    def name(self) -> str:
        """A label for runtime collection reporting."""
        return "authentication"

    def client(self, ctx: Any, name: str) -> IdentityProviderClient:
        """The identity provider client declared as ``name``."""
        return self._hold(ctx, "identity_provider_clients", name, self._build_client)

    def provider(self, ctx: Any, name: str) -> IdentityProvider:
        """The identity provider declared as ``name``."""
        return self._hold(ctx, "identity_providers", name, self._build_provider)

    def policy(self, ctx: Any, name: str) -> AuthenticationPolicy:
        """The authentication policy declared as ``name``."""
        return self._hold(ctx, "authentication_policies", name, self._build_policy)

    def _hold(self, ctx: Any, collection: str, name: str,
              build: Callable[[Any, Any], _Built]) -> _Built:
        """The held object for one declaration, built from it the first time."""
        key = (_config_identity(ctx), collection, str(name))
        held = self._held.get(key)
        if held is None:
            held = build(ctx, _declared(ctx, collection, name))
            self._held[key] = held
        return held

    def _build_policy(self, ctx: Any, record: Any) -> AuthenticationPolicy:
        """An authentication policy from its declaration."""
        return AuthenticationPolicy(name=_field(record, "name"), pkce=_field(record, "pkce"))

    def _build_provider(self, ctx: Any, record: Any) -> IdentityProvider:
        """An identity provider and the governed connection it is reached through."""
        name = str(_field(record, "name") or "")
        connection_name = str(_field(record, "connection") or "")
        if not connection_name:
            raise ConfigError(f"identity provider '{name}': no connection is named.")
        return IdentityProvider(
            name=name, connection=connection_owner().resolve(ctx, connection_name),
        )

    def _build_client(self, ctx: Any, record: Any) -> IdentityProviderClient:
        """An identity provider client and the provider and policy it references."""
        name = str(_field(record, "name") or "")
        return IdentityProviderClient(
            name=name,
            client_id=_field(record, "client_id"),
            client_secret=SecretReference.from_declaration(
                _field(record, "client_secret"), owner=f"identity provider client '{name}'",
            ),
            secrets=SecretResolver.for_context(ctx),
            provider=self.provider(ctx, _field(record, "provider")),
            policy=self.policy(ctx, _field(record, "policy")),
            redirect_uri=_field(record, "redirect_uri"),
        )

    def close(self) -> None:
        """Hold nothing. Connections are closed by their own owner."""
        self._held = {}


_OWNER = AuthenticationOwner()


def authentication_owner() -> AuthenticationOwner:
    """Return the runtime's authentication owner."""
    return _OWNER
