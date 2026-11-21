"""Secrets (#1532): governed references, the native credential store, and one resolver.

``SecretReference`` declares where a credential is kept; ``CredentialStore``
owns the operating system's native store; ``SecretResolver`` is the only thing
that turns a reference into a value. Every consumer in the estate resolves
credentials through ``SecretResolver``.
"""

from rey_lib.secrets.credential_store import CredentialStore, credential_store
from rey_lib.secrets.secret_reference import SecretReference
from rey_lib.secrets.secret_resolver import SecretResolver

__all__ = ["CredentialStore", "SecretReference", "SecretResolver", "credential_store"]
