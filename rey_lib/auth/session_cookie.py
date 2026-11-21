"""The cookie an authenticated session is carried in, and what it requires (#1528).

A ``SessionCookie`` is the authentication contract's cookie policy for one
browser-facing origin -- the origin the browser actually reaches the server
at. The server that delivers the cookie applies it at its HTTP boundary; it
decides nothing about it.

- **One name**, ``rey_session``. Its value is an authenticated session's opaque
  id and nothing else; no provider token is ever put in a cookie.
- **Always** ``HttpOnly``, ``SameSite=Lax``, ``Path=/`` and host-only (no
  ``Domain`` attribute).
- **``Secure`` exactly when the origin is HTTPS.** Plain HTTP is accepted only
  on a loopback address, for local development; an HTTP origin on any other
  host is refused rather than given a weaker cookie.
- **The callback is on this origin.** A client's registered redirect URI must
  sit on the browser-facing origin, or the cookie set by the callback would
  belong to another site.
- **State-changing requests come from this origin.** ``require_same_origin``
  checks a request's ``Origin`` header against it; a missing or different
  origin is refused (cross-site request forgery). ``SameSite=Lax`` alone does
  not do this.
"""

from __future__ import annotations

import ipaddress
import re
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

from rey_lib.errors.error_utils import AuthenticationError, ConfigError

__all__ = ["SessionCookie"]

#: The default port of each scheme a browser-facing origin may use.
_DEFAULT_PORTS = {"http": 80, "https": 443}

#: What a session id may consist of: the URL-safe alphabet it is generated in.
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def _origin_of(uri: str) -> str:
    """The serialized origin of ``uri`` -- scheme, host and non-default port.

    Raises:
        ConfigError: When the URI has no http(s) scheme or no host.
    """
    parts = urlsplit(str(uri or "").strip())
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        raise ConfigError(f"'{uri}' is not an http or https URL with a host.")
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    return f"{scheme}://{host}" + (f":{port}" if port and port != _DEFAULT_PORTS[scheme] else "")


class SessionCookie:
    """The authenticated-session cookie for one browser-facing origin.

    Args:
        origin: Where the browser reaches the server: ``scheme://host[:port]``.

    Raises:
        ConfigError: When the origin is not one, carries a path, query or
            credentials, or is plain HTTP on a host that is not a loopback
            address.
    """

    #: The cookie's name.
    NAME = "rey_session"

    __slots__ = ("_origin", "_secure")

    def __init__(self, origin: str) -> None:
        parts = urlsplit(str(origin or "").strip())
        if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
            raise ConfigError(f"'{origin}' is not an origin: scheme, host and port only.")
        self._origin = _origin_of(origin)
        self._secure = parts.scheme.lower() == "https"
        if not self._secure and not self._is_loopback(parts.hostname or ""):
            raise ConfigError(
                f"the browser-facing origin {self._origin} is plain HTTP on a host that "
                "is not a loopback address; HTTPS and a Secure cookie are required there."
            )

    @staticmethod
    def _is_loopback(host: str) -> bool:
        """Whether ``host`` is a loopback IP address. A name is never taken as one."""
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def __repr__(self) -> str:
        return f"<SessionCookie {self._origin} secure={self._secure}>"

    @property
    def origin(self) -> str:
        """The browser-facing origin this cookie belongs to."""
        return self._origin

    @property
    def secure(self) -> bool:
        """Whether the cookie carries ``Secure``: exactly when the origin is HTTPS."""
        return self._secure

    def require_on_origin(self, uri: str) -> None:
        """Refuse a URI -- a client's redirect URI -- that is not on this origin.

        Raises:
            ConfigError: When it is on another origin, or is not a URL at all.
        """
        if _origin_of(uri) != self._origin:
            raise ConfigError(
                f"the redirect URI is on {_origin_of(uri)}, not on the browser-facing "
                f"origin {self._origin}; they must be the same."
            )

    def issue(self, session_id: str, max_age: int) -> str:
        """The ``Set-Cookie`` value that hands a browser one session id.

        Raises:
            ConfigError: When the id is not an opaque session id, or the age is
                not a positive number of seconds.
        """
        if not _SESSION_ID.match(str(session_id or "")):
            raise ConfigError("A session cookie carries an opaque session id only.")
        if isinstance(max_age, bool) or not isinstance(max_age, int) or max_age <= 0:
            raise ConfigError("A session cookie's Max-Age is a positive number of seconds.")
        return self._header(str(session_id), max_age)

    def expire(self) -> str:
        """The ``Set-Cookie`` value that tells a browser to drop the cookie now."""
        return self._header("", 0)

    def _header(self, value: str, max_age: int) -> str:
        """One ``Set-Cookie`` value under this policy's attributes. No Domain."""
        attributes = [f"{self.NAME}={value}", f"Max-Age={max_age}", "Path=/",
                      "HttpOnly", "SameSite=Lax"]
        if self._secure:
            attributes.append("Secure")
        return "; ".join(attributes)

    def session_id(self, cookie_header: str | None) -> str:
        """The session id a request's ``Cookie`` header carries, or empty.

        A malformed header, or a value that is not a session id, carries none.
        """
        jar = SimpleCookie()
        try:
            jar.load(str(cookie_header or ""))
        except CookieError:
            return ""
        morsel = jar.get(self.NAME)
        value = morsel.value if morsel is not None else ""
        return value if _SESSION_ID.match(value) else ""

    def require_same_origin(self, origin_header: str | None) -> None:
        """Refuse a state-changing request that did not come from this origin.

        Raises:
            AuthenticationError: When the ``Origin`` header is missing, or names
                another origin.
        """
        given = str(origin_header or "").strip()
        if not given:
            raise AuthenticationError("The request carried no Origin; it is refused.")
        try:
            same = _origin_of(given) == self._origin
        except ConfigError:
            same = False
        if not same:
            raise AuthenticationError("The request came from another origin; it is refused.")
