"""PostgreSQL 18 OAuth: presenting a user's bearer token through libpq (#1565).

PostgreSQL 18 authenticates a connection with an OAuth bearer token (SASL
OAUTHBEARER): the server's validator checks the token and establishes the login
it names. libpq asks the application for the token through one process-wide hook,
``PQsetAuthDataHook`` with ``PQAUTHDATA_OAUTH_BEARER_TOKEN``. Psycopg does not yet
expose that hook (psycopg#1190), so this module installs it on the libpq psycopg
itself uses -- for the binary build, the libpq bundled in its wheel; for the
pure-python build, the one it loaded -- and nowhere else.

**This is the whole compatibility layer.** Applications never see it: a
connection is opened inside :meth:`OAuthBearerHook.presenting`, which says which
token that connection presents, and nothing else changes about how it is opened.
When psycopg supports OAuth natively, this module is replaced and its callers'
contracts stay as they are.

**Isolation.** The hook is process-wide but the token is not: the token a
connection presents is the one presented by the thread (or task) opening it, held
in a context variable for exactly that connect. A connect opened outside
``presenting`` presents no token, and libpq refuses it -- there is no fallback.

**Nothing is logged.** A token never appears in a message, a repr or an error.

The libpq declarations come from PostgreSQL 18's ``libpq-fe.h``: ``PGauthData``
(``PQAUTHDATA_OAUTH_BEARER_TOKEN`` = 1), ``PGoauthBearerRequest`` and
``PQauthDataHook_type``. With ``oauth_issuer`` set to the issuer's full discovery
URI, libpq skips discovery and asks for the token before its first SASL message.
"""

from __future__ import annotations

import contextvars
import ctypes
import glob
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from rey_lib.errors.error_utils import ConfigError

__all__ = ["OAuthBearerHook", "oauth_bearer_hook"]

#: The first libpq that carries the OAuth hook.
_MINIMUM_LIBPQ = 180000

#: PGauthData's member for a bearer-token request (libpq-fe.h, PostgreSQL 18).
_OAUTH_BEARER_TOKEN = 1

#: The token presented by the connect in progress on this thread or task.
_PRESENTED: contextvars.ContextVar[bytes | None] = contextvars.ContextVar(
    "rey_postgres_oauth_token", default=None)


class _BearerRequest(ctypes.Structure):
    """PGoauthBearerRequest: the hook's inputs, and the token it answers with."""


_ASYNC = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(_BearerRequest),
                          ctypes.POINTER(ctypes.c_int))
_CLEANUP = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.POINTER(_BearerRequest))
_BearerRequest._fields_ = [
    ("openid_configuration", ctypes.c_char_p),
    ("scope", ctypes.c_char_p),
    ("async_", _ASYNC),
    ("cleanup", _CLEANUP),
    ("token", ctypes.c_void_p),
    ("user", ctypes.c_void_p),
]
_HOOK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)


class OAuthBearerHook:
    """libpq's bearer-token hook, installed once on one libpq.

    Args:
        libpq: The libpq psycopg connects through, as a loaded library.

    Raises:
        ConfigError: When that libpq predates PostgreSQL 18 or carries no hook.
    """

    def __init__(self, libpq: Any) -> None:
        version = int(libpq.PQlibVersion()) if hasattr(libpq, "PQlibVersion") else 0
        if version < _MINIMUM_LIBPQ or not hasattr(libpq, "PQsetAuthDataHook"):
            raise ConfigError(
                f"PostgreSQL OAuth needs libpq 18 or later with PQsetAuthDataHook; the libpq "
                f"psycopg connects through is version {version}."
            )
        self._libpq = libpq
        self._libpq.PQgetAuthDataHook.restype = _HOOK
        self._libpq.PQsetAuthDataHook.argtypes = [_HOOK]
        self._lock = threading.Lock()
        self._installed = False
        self._previous: Any = None
        # Callbacks and token buffers libpq holds pointers to must outlive its use.
        self._hook = _HOOK(self._answer)
        self._cleanup = _CLEANUP(self._release)
        self._held: dict[int, ctypes.Array[ctypes.c_char]] = {}

    def __repr__(self) -> str:
        return f"<OAuthBearerHook installed={self._installed}>"

    @property
    def installed(self) -> bool:
        """Whether the hook is in place on this libpq."""
        return self._installed

    def install(self) -> None:
        """Put the hook in place, once; any hook already there answers everything else."""
        with self._lock:
            if self._installed:
                return
            self._previous = self._libpq.PQgetAuthDataHook()
            self._libpq.PQsetAuthDataHook(self._hook)
            self._installed = True

    @contextmanager
    def presenting(self, token: str) -> Iterator[None]:
        """Open connections inside this block presenting ``token``, and only those.

        Raises:
            ConfigError: When the token is empty.
        """
        if not token:
            raise ConfigError("PostgreSQL OAuth: an empty token is never presented.")
        self.install()
        mark = _PRESENTED.set(token.encode("utf-8"))
        try:
            yield
        finally:
            _PRESENTED.reset(mark)

    # -- libpq callbacks --------------------------------------------------------------

    def _answer(self, kind: int, conn: Any, data: Any) -> int:
        """PQauthDataHook: a bearer-token request is answered with the presented token."""
        if kind != _OAUTH_BEARER_TOKEN:
            return int(self._previous(kind, conn, data)) if self._previous else 0
        token = _PRESENTED.get()
        if token is None:
            # No token was presented for this connect: refuse, never fall through to
            # another flow.
            return -1
        request = ctypes.cast(data, ctypes.POINTER(_BearerRequest)).contents
        buffer = ctypes.create_string_buffer(token)
        self._held[ctypes.addressof(request)] = buffer
        request.token = ctypes.addressof(buffer)
        request.cleanup = self._cleanup
        return 1

    def _release(self, conn: Any, request: Any) -> None:
        """libpq is done with the token: drop it."""
        held = self._held.pop(ctypes.addressof(request.contents), None)
        if held is not None:
            ctypes.memset(held, 0, len(held))


def _psycopg_libpq() -> Any:
    """The libpq psycopg connects through: its wheel's bundled copy, or the one it loaded."""
    import psycopg  # noqa: PLC0415
    from psycopg import pq  # noqa: PLC0415

    if pq.__impl__ == "python":
        from psycopg.pq import _pq_ctypes  # noqa: PLC0415

        return _pq_ctypes.pq
    import psycopg_binary  # noqa: PLC0415

    root = os.path.dirname(psycopg_binary.__file__)
    found = sorted(glob.glob(os.path.join(root, "..", "psycopg_binary.libs", "libpq*"))
                   + glob.glob(os.path.join(root, ".dylibs", "libpq*")))
    if not found:
        raise ConfigError(
            f"PostgreSQL OAuth: psycopg {psycopg.__version__} ({pq.__impl__}) bundles no libpq "
            "this hook can be installed on."
        )
    return ctypes.CDLL(found[0])


#: The process's one hook, made on first use (libpq's hook is process-wide).
_OWNER: dict[str, OAuthBearerHook] = {}
_OWNER_LOCK = threading.Lock()


def oauth_bearer_hook() -> OAuthBearerHook:
    """The process's one hook, on the libpq psycopg connects through."""
    with _OWNER_LOCK:
        if "hook" not in _OWNER:
            _OWNER["hook"] = OAuthBearerHook(_psycopg_libpq())
        return _OWNER["hook"]
