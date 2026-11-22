"""Authentication objects (#1527, #1528): identity providers, their clients and policies,
and the authenticated sessions a login produces.

Reusable rey_lib objects, consumed by the BFF and owned here. Every request they
make goes through the installation's governed ``HttpConnection``; Rey Auth and
external providers are the same objects with different declarations. Secrets
are not theirs: a client holds a ``rey_lib.secrets.SecretReference`` and resolves
it through ``rey_lib.secrets.SecretResolver`` at the point of use (#1532).
Authentication state -- pending logins and authenticated sessions -- is the
``AuthenticationOwner``'s; the cookie a session travels in is ``SessionCookie``'s
policy, applied by whichever server delivers it.
"""

from rey_lib.auth.authenticated_session import AuthenticatedSession
from rey_lib.auth.authentication_policy import AuthenticationPolicy
from rey_lib.auth.identity_provider import IdentityProvider
from rey_lib.auth.identity_provider_client import AuthorizationRequest, IdentityProviderClient
from rey_lib.auth.owner import AccessGrant, AuthenticationOwner, authentication_owner
from rey_lib.auth.session_cookie import SessionCookie

__all__ = [
    "AccessGrant",
    "AuthenticatedSession",
    "AuthenticationOwner",
    "AuthenticationPolicy",
    "AuthorizationRequest",
    "IdentityProvider",
    "IdentityProviderClient",
    "SessionCookie",
    "authentication_owner",
]
