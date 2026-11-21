"""Authentication objects (#1527): identity providers, their clients and policies.

Reusable rey_lib objects, consumed by the BFF and owned here. Every request they
make goes through the installation's governed ``HttpConnection``; Rey Auth and
external providers are the same objects with different declarations. Secrets
are not theirs: a client holds a ``rey_lib.secrets.SecretReference`` and resolves
it through ``rey_lib.secrets.SecretResolver`` at the point of use (#1532).
"""

from rey_lib.auth.authentication_policy import AuthenticationPolicy
from rey_lib.auth.identity_provider import IdentityProvider
from rey_lib.auth.identity_provider_client import AuthorizationRequest, IdentityProviderClient
from rey_lib.auth.owner import AuthenticationOwner, authentication_owner

__all__ = [
    "AuthenticationOwner",
    "AuthenticationPolicy",
    "AuthorizationRequest",
    "IdentityProvider",
    "IdentityProviderClient",
    "authentication_owner",
]
