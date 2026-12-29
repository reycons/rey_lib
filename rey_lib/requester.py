"""Who a process does its work for, as the trusted side established it (#3283).

A governed object that protects something -- a File, a folder listing, an
application's file operations -- asks this one object whether the work it is about to
do may be done for whoever asked. It is never handed the answer by a caller: a route, a
command, a page field or a File's own facts can neither state nor change it.

Where it comes from:

- the launcher states it to every process it starts (``LaunchedApp.launch``), from the
  validated Keycloak groups of the session that asked, or as its own requester when no
  session did;
- a launched process that was told nothing, or something unreadable, works for an
  UNCLASSIFIED requester;
- a process nobody launched (an operator's command line, the Console's server itself)
  works for the INSTALLATION.

A person is recognised only by membership of the Keycloak group the installation
declares in ``security.person_keycloak_group``. Everyone else who signs in -- an AI
identity, an account in no group, any account where the installation declares no such
group -- is not a person, and reaches only the roots named in
``security.ai_allowed_roots``: none by default.

This is the application's half of the boundary. Code that reads the filesystem without
these objects, and a process whose code or environment an AI can write, are the
infrastructure's (#3285, #3286).
"""

from __future__ import annotations

import json
import os

from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from rey_lib.errors.error_utils import ConfigError
from rey_lib.logs import AppLogger

__all__ = [
    "AccessRefused", "LAUNCH_PORT_ENV", "REQUESTER_ENV", "Requester", "SESSION_REQUEST_ATTR",
]

_logger = AppLogger(__name__)

#: Set by the launcher on every application it starts: how that process knows it was
#: launched, and so that a missing statement is a refusal and not an operator's shell.
LAUNCH_PORT_ENV = "REY_APP_EXECUTE_PORT"
#: The launcher's statement of who a launched process works for. No credential is in it.
REQUESTER_ENV = "REY_APP_REQUESTER"
#: Set on a page's runtime where it is bound to its session: work done through it is a
#: session's, whether or not that session holds a credential.
SESSION_REQUEST_ATTR = "_rey_session_request"

_PERSON = "person"
_INSTALLATION = "installation"
_AI = "ai"
_UNCLASSIFIED = "unclassified"
_KINDS = (_PERSON, _INSTALLATION, _AI, _UNCLASSIFIED)


class AccessRefused(ConfigError):
    """The requester may not do this. The message names no content and no location."""


class Requester:
    """Who work is done for, and what that lets the work reach. Never changed once made.

    Args:
        kind: ``person``, ``installation``, ``ai`` or ``unclassified``.
        login: The login the identity provider stated; empty where no session asked.
        issuer: Who stated it.
        roots: The resolved locations open to a requester who is not a person.
    """

    __slots__ = ("_kind", "_login", "_issuer", "_roots")

    def __init__(self, kind: str, *, login: str = "", issuer: str = "",
                 roots: tuple[Path, ...] = ()) -> None:
        self._kind = kind if kind in _KINDS else _UNCLASSIFIED
        self._login = str(login)
        self._issuer = str(issuer)
        self._roots = tuple(roots)

    def __repr__(self) -> str:
        return f"<Requester {self._kind} {self._login or '-'}>"

    # -- how one is established --------------------------------------------------

    @classmethod
    def current(cls) -> Requester:
        """Who this process works for, as its launcher stated it."""
        return _stated(os.environ.get(LAUNCH_PORT_ENV), os.environ.get(REQUESTER_ENV))

    @classmethod
    def of(cls, ctx: Any) -> Requester:
        """Who work done through ``ctx`` is for.

        The signed-in user of the context's session, classified by the groups in the
        credential the connection owner holds for them; an unclassified requester where
        a session asked and holds none; otherwise whoever this process works for. A
        process that works for someone who is not a person never answers one.

        Raises:
            ConfigError: When ``security.ai_allowed_roots`` names an unknown path.
        """
        from rey_lib.db.connection import (  # noqa: PLC0415 -- import cycle
            DATABASE_IDENTITY_ATTR, connection_owner,
        )

        process = cls.current()
        identity = str(getattr(ctx, DATABASE_IDENTITY_ATTR, "") or "")
        if process.restricted or not (identity or getattr(ctx, SESSION_REQUEST_ATTR, False)):
            return process
        held: list[Any] = []
        if identity:
            connection_owner().watch(identity, held.append)()
        security = getattr(ctx, "security", None)
        roots = _ai_roots(ctx, security)
        if not held:
            return cls(_UNCLASSIFIED, roots=roots)
        credential = held[0]
        group = str(_setting(security, "person_keycloak_group") or "").strip()
        kind = _PERSON if group and credential.is_member_of(group) else _AI
        return cls(kind, login=credential.login, issuer=credential.issuer, roots=roots)

    def environment(self) -> dict[str, str]:
        """This requester as a launcher states it to the process it starts."""
        return {REQUESTER_ENV: json.dumps({
            "kind": self._kind, "login": self._login, "issuer": self._issuer,
            "roots": [str(root) for root in self._roots]})}

    # -- what it may do ----------------------------------------------------------

    @property
    def restricted(self) -> bool:
        """Whether this requester reaches only what is opened to AI: anyone not a person."""
        return self._kind not in (_PERSON, _INSTALLATION)

    def require(self, path: Path | str, operation: str) -> None:
        """Refuse ``operation`` on ``path`` unless this requester may reach it.

        The location is resolved here, so traversal and symlinks are judged by where
        they lead. A refusal is recorded; the caller records what it goes on to do.

        Raises:
            AccessRefused: When a restricted requester's roots do not hold it.
        """
        if not self.restricted:
            return
        location = Path(path).expanduser().resolve()
        if not any(location.is_relative_to(root) for root in self._roots):
            self.record(path, operation, allowed=False)
            raise AccessRefused("This location is not open to the identity that asked for it.")

    def require_person(self, path: Path | str, operation: str) -> None:
        """Refuse ``operation`` to anyone but a person, whatever roots are open.

        Raises:
            AccessRefused: When the requester is not a person.
        """
        if self.restricted:
            self.record(path, operation, allowed=False)
            raise AccessRefused("Only a person may do this; the identity that asked is not one.")

    def record(self, path: Path | str, operation: str, *, allowed: bool = True) -> None:
        """Record one attempt: who, what, where and the outcome; never contents.

        Only a session's attempts are access to audit: the installation's own work is
        recorded by its runs.
        """
        if self._kind == _INSTALLATION:
            return
        log = _logger.info if allowed else _logger.warning
        log("access %s: requester=%s issuer=%s classification=%s operation=%s resource=%s",
            "allowed" if allowed else "denied", self._login or "-", self._issuer or "-",
            self._kind, operation, path)


@lru_cache(maxsize=8)
def _stated(port: str | None, statement: str | None) -> Requester:
    """The requester a process's launch says it works for; read once per statement."""
    if not statement:
        return Requester(_UNCLASSIFIED if port else _INSTALLATION)
    try:
        stated = json.loads(statement)
        return Requester(str(stated["kind"]), login=str(stated.get("login") or ""),
                         issuer=str(stated.get("issuer") or ""),
                         roots=tuple(Path(root) for root in stated.get("roots") or ()))
    except (ValueError, KeyError, TypeError, AttributeError):
        return Requester(_UNCLASSIFIED)


def _setting(security: Any, name: str) -> Any:
    """One field of the installation's security block, a Namespace or a mapping."""
    if isinstance(security, Mapping):
        return security.get(name)
    return getattr(security, name, None)


def _ai_roots(ctx: Any, security: Any) -> tuple[Path, ...]:
    """The named paths ``security.ai_allowed_roots`` opens to AI, resolved; none by default."""
    names = _setting(security, "ai_allowed_roots") or ()
    return tuple(ctx.paths.resolve(str(name)).expanduser().resolve() for name in names)
