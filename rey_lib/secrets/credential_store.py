"""The operating system's native credential store, behind one Rey object (#1532).

``CredentialStore`` owns storing and retrieving credentials: macOS Keychain,
Windows Credential Locker, the Secret Service on Linux. Python's ``keyring``
reaches each through its native API -- no subprocess, no command-line argument,
no temporary file -- and this object is the only place in the estate that calls
``keyring``. Consumers never handle a platform difference.

**An insecure or unusable store is refused, never fallen back from.** Before the
first operation the active backend is validated by what it does, not only by
what it is called: every backend behind it must declare itself a secure native
store (keyring priority 1 or higher -- keyring's ``fail`` and ``null`` backends
and plaintext stores declare less), and a probe credential must store, read back
identically and delete. A store that fails either check raises ``ConfigError``;
nothing is ever written in plaintext instead.

No secret appears in a representation, a message or a log line: errors name the
service, the account and the backend, never a value.
"""

from __future__ import annotations

import secrets as _secrets
import threading
from typing import Any

import keyring
from keyring.backend import KeyringBackend
from keyring.errors import KeyringError, PasswordDeleteError

from rey_lib.errors.error_utils import ConfigError
from rey_lib.logs import AppLogger

__all__ = ["CredentialStore", "credential_store"]

_logger = AppLogger(__name__)

#: The lowest keyring priority a secure native store declares. keyring's own
#: fail (0) and null (-1) backends, and plaintext stores, declare less.
_SECURE_PRIORITY = 1

#: The service the behaviour probe files its throwaway credential under.
_PROBE_SERVICE = "rey-credential-store-probe"


def _name(backend: Any) -> str:
    """A backend's name for messages: its module and class."""
    return f"{type(backend).__module__}.{type(backend).__name__}"


class CredentialStore:
    """The native credential store: get, set, delete and existence, by service and account.

    Args:
        backend: The keyring backend to use. None uses keyring's active backend
            for this platform -- the supported path. A backend is given only to
            answer through a different store in a test.
    """

    def __init__(self, backend: KeyringBackend | None = None) -> None:
        self._backend = backend
        self._lock = threading.Lock()
        self._verified = False

    def __repr__(self) -> str:
        state = "verified" if self._verified else "unverified"
        return f"<CredentialStore {_name(self._active())} {state}>"

    # -- the backend ----------------------------------------------------------

    def _active(self) -> KeyringBackend:
        """The backend in use."""
        return self._backend if self._backend is not None else keyring.get_keyring()

    @property
    def backend_name(self) -> str:
        """The active backend, by module and class."""
        return _name(self._active())

    def _require_usable(self) -> KeyringBackend:
        """The backend, validated once by declaration and by behaviour.

        Raises:
            ConfigError: When no secure native store is available here.
        """
        backend = self._active()
        with self._lock:
            if self._verified:
                return backend
            members = list(getattr(backend, "backends", None) or [backend])
            weak = [m for m in members if getattr(m, "priority", 0) < _SECURE_PRIORITY]
            if not members or weak:
                raise ConfigError(
                    "No secure native credential store is available here (backend "
                    f"{_name(backend)}; insecure or unavailable: "
                    f"{', '.join(_name(m) for m in weak) or 'none found'}). Declare "
                    "this secret with source env instead, explicitly."
                )
            self._probe(backend)
            self._verified = True
            _logger.debug("credential store: %s verified", _name(backend))
            return backend

    def _probe(self, backend: KeyringBackend) -> None:
        """Store, read back and delete a throwaway credential; refuse if any step fails."""
        account = _secrets.token_hex(8)
        value = _secrets.token_urlsafe(24)
        try:
            backend.set_password(_PROBE_SERVICE, account, value)
            read = backend.get_password(_PROBE_SERVICE, account)
            backend.delete_password(_PROBE_SERVICE, account)
            gone = backend.get_password(_PROBE_SERVICE, account) is None
        except KeyringError as exc:
            raise ConfigError(
                f"The credential store {_name(backend)} failed its behaviour check "
                f"({type(exc).__name__})."
            ) from exc
        if read != value or not gone:
            raise ConfigError(
                f"The credential store {_name(backend)} failed its behaviour check: a "
                "probe credential was not stored, read back and deleted intact."
            )

    # -- operations -------------------------------------------------------------

    def get(self, service: str, account: str) -> str:
        """The credential filed under ``service`` / ``account``.

        Raises:
            ConfigError: When the store is unusable, or holds no such credential.
        """
        backend = self._require_usable()
        try:
            value = backend.get_password(service, account)
        except KeyringError as exc:
            raise ConfigError(
                f"The credential store could not read {service}/{account} "
                f"({type(exc).__name__})."
            ) from exc
        if not value:
            raise ConfigError(f"The credential store holds no credential for {service}/{account}.")
        return value

    def exists(self, service: str, account: str) -> bool:
        """Whether a credential is filed under ``service`` / ``account``. Only a boolean.

        Raises:
            ConfigError: When the store is unusable or cannot be read.
        """
        backend = self._require_usable()
        try:
            return bool(backend.get_password(service, account))
        except KeyringError as exc:
            raise ConfigError(
                f"The credential store could not read {service}/{account} "
                f"({type(exc).__name__})."
            ) from exc

    def set(self, service: str, account: str, secret: str) -> None:
        """File ``secret`` under ``service`` / ``account``, replacing any held there.

        Raises:
            ConfigError: When the secret is empty, or the store is unusable or refuses.
        """
        if not secret:
            raise ConfigError(f"An empty credential is not stored ({service}/{account}).")
        backend = self._require_usable()
        try:
            backend.set_password(service, account, secret)
        except KeyringError as exc:
            raise ConfigError(
                f"The credential store could not store {service}/{account} "
                f"({type(exc).__name__})."
            ) from exc

    def delete(self, service: str, account: str) -> bool:
        """Delete the credential under ``service`` / ``account``.

        Returns:
            True when one was deleted; False when none was there.

        Raises:
            ConfigError: When the store is unusable, or the deletion failed --
                including a credential still present after the backend refused.
                A failed deletion is never reported as one that succeeded.
        """
        backend = self._require_usable()
        try:
            backend.delete_password(service, account)
        except PasswordDeleteError as exc:
            if self.exists(service, account):
                raise ConfigError(
                    f"The credential store failed to delete {service}/{account}; it is "
                    "still held."
                ) from exc
            return False
        except KeyringError as exc:
            raise ConfigError(
                f"The credential store failed to delete {service}/{account} "
                f"({type(exc).__name__})."
            ) from exc
        if self.exists(service, account):
            raise ConfigError(
                f"The credential store reported {service}/{account} deleted, but it is "
                "still held."
            )
        return True


#: The runtime's one store. Building it touches nothing: the backend is
#: validated on first use, so a process that resolves only env references never
#: probes a credential store.
_STORE = CredentialStore()


def credential_store() -> CredentialStore:
    """The runtime's credential store: one object, over this platform's native backend."""
    return _STORE
