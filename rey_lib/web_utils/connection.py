"""A configured HTTP endpoint, as one shared Rey connection over corehttp.

The outbound counterpart of a database ``Connection``: declared in
``connections.yaml`` with ``provider: http``, resolved by name through the same
``ConnectionOwner``, held for the runtime and closed at its shutdown.

**corehttp is the HTTP substrate** (backlogs 664-666). Its ``PipelineClient``,
``HttpRequest``, ``HttpResponse``, transport and policies are used as they are;
this module builds one client from the connection's record and owns its
lifetime. HTTPX is reached only through corehttp's ``HttpXTransport``.

What it owns
------------
- the connection's name, as immutable identity, and its resolved configuration
- building exactly one corehttp client from that configuration -- base URL,
  default headers, timeout, TLS verification, and the authentication header,
  whose value is a secret reference read at each request
- whether that credential is required (``auth.required``, default true): a
  required one whose variable is unset is a ConfigError before anything is
  sent; an optional one is simply not sent while its variable is unset
- the client's lifetime: built on first use, reused after, closed once
- the credential's boundary: an authenticated connection sends its credential
  only to the HTTPS origin its base URL declares, never through a redirect
- keeping the shared client stateless: it stores no cookies

What it does not own
--------------------
- the operation. A caller builds a corehttp ``HttpRequest``; ``format_url``
  joins a path onto the base URL; per-call options go to corehttp unchanged.
- interpreting a response. Any status that came back is returned as it came.
  Only a request that could not be sent or answered raises.
- retries, proxies, logging and tracing policies. The policy list is exactly
  default headers and the credential.
"""

from __future__ import annotations

import http.cookiejar
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

import httpx
from corehttp.exceptions import ServiceRequestError, ServiceResponseError
from corehttp.rest import HttpRequest, HttpResponse
from corehttp.runtime import PipelineClient
from corehttp.runtime.policies import HeadersPolicy, SansIOHTTPPolicy
from corehttp.transport import HttpTransport
from corehttp.transport.httpx import HttpXTransport

from rey_lib.errors.error_utils import ConfigError, HttpTransportError
from rey_lib.logs import AppLogger
from rey_lib.logs.app_logger import redacted_url
from rey_lib.secrets import SecretReference, SecretResolver

__all__ = ["HttpConnection"]

_logger = AppLogger(__name__)

#: The port a scheme means when a URL names none.
_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}


def _field(record: Any, name: str) -> Any:
    """One field of a configuration record, whether a Namespace or a dict."""
    if isinstance(record, Mapping):
        return record.get(name)
    return getattr(record, name, None)


def _mapping(value: Any) -> dict[str, Any]:
    """A configured mapping as a plain dict, whether a Namespace or a dict."""
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    return dict(vars(value))


def _origin(url: Any) -> tuple[str, str, Optional[int]]:
    """Normalised scheme, host and effective port of ``url``."""
    parts = urlsplit(str(url))
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    return scheme, (parts.hostname or "").lower(), port or _DEFAULT_PORTS.get(scheme)


def _authorized_ca_bundle(name: str, verify: str, ctx: Any) -> Path:
    """The CA bundle a connection's ``verify`` names, authorized by the installation (#1527).

    A CA-bundle path is a file the installation lets this runtime read, so the
    installation's one path authority -- ``ctx.paths``, the PathResolver --
    decides it, exactly as it decides every other configured file. There is no
    second path check here: a connection whose context carries no installation
    paths cannot name a CA bundle at all.

    Raises:
        ConfigError: When ``verify`` is blank, the context has no PathResolver,
            the PathResolver refuses the location, or what it names is not a
            file -- each naming the connection and the CA bundle.
    """
    if not verify.strip():
        raise ConfigError(f"connection '{name}': verify names a CA bundle path that is blank.")
    paths = getattr(ctx, "paths", None)
    if paths is None or not callable(getattr(paths, "authorize", None)):
        raise ConfigError(
            f"connection '{name}': verify names a CA bundle ({verify}), which only an "
            "installation's PathResolver may authorize; this connection's context has none."
        )
    try:
        bundle = paths.authorize(verify)
    except ConfigError as exc:
        raise ConfigError(
            f"connection '{name}': verify names a CA bundle the installation does not "
            f"authorize: {exc}"
        ) from exc
    if not Path(bundle).is_file():
        raise ConfigError(
            f"connection '{name}': verify names a CA bundle that does not exist: {bundle}"
        )
    return Path(bundle)


def _refusing_jar() -> http.cookiejar.CookieJar:
    """A cookie jar that accepts no cookie, so the shared client keeps none."""
    return http.cookiejar.CookieJar(
        policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[]),
    )


class _WireClient(httpx.Client):
    """Adapt corehttp b7's raw-body argument to HTTPX's public content API."""

    def build_request(self, *args: Any, **kwargs: Any) -> httpx.Request:
        data = kwargs.get("data")
        if data is not None and not isinstance(data, Mapping):
            # corehttp has already encoded JSON/text/bytes. Preserve those bytes;
            # mappings stay data= for HTTPX's form and multipart encoders.
            kwargs["content"] = kwargs.pop("data")
        return super().build_request(*args, **kwargs)


def _new_wire_client(**options: Any) -> httpx.Client:
    """Build the HTTPX client. The one place this module constructs it."""
    return _WireClient(**options)


def _new_transport(*, timeout_seconds: float, verify: Any) -> HttpXTransport:
    """Build the corehttp transport over a client that keeps no cookies.

    ``HttpXTransport`` has no cookie option, so the HTTPX client is built here
    and handed over through corehttp's own ``client=`` parameter -- the only
    reason this module builds it. Environment proxies and certificates are off
    (``trust_env=False``) and redirects are not followed unless a call asks.
    """
    return HttpXTransport(
        client=_new_wire_client(
            trust_env=False,
            verify=verify,
            cookies=_refusing_jar(),
            follow_redirects=False,
        ),
        client_owner=True,
        connection_timeout=timeout_seconds,
        read_timeout=timeout_seconds,
    )


class _CredentialHeaderPolicy(SansIOHTTPPolicy):
    """The connection's credential header, its value resolved at each request (#1532).

    The value is the shared SecretResolver's to produce, from the connection's
    declared SecretReference; this policy only places it in the header, so it is
    held by nothing between requests and a rotated credential is sent from the
    next one. Whether the credential is REQUIRED is the connection's to say
    (``auth.required``, default true): a required credential that does not
    resolve stops the request before it is sent; an optional one is simply not
    sent while it does not resolve. An undeclared reference is a configuration
    mistake and is refused either way.
    """

    def __init__(
        self, secrets: SecretResolver, credential: SecretReference, header: str, *,
        prefix: Optional[str], required: bool, connection_name: str, configured: str,
    ) -> None:
        super().__init__()
        self._secrets = secrets
        self._credential = credential
        self._header = header
        self._header_prefix = f"{prefix} " if prefix else ""
        self._required = required
        self._connection_name = connection_name
        self._configured = configured

    def __repr__(self) -> str:
        return f"<_CredentialHeaderPolicy {self._header} {self._credential.describe()}>"

    def _value(self) -> Optional[str]:
        """The credential now; None when an optional one does not resolve.

        Raises:
            ConfigError: For an undeclared reference, or a required credential that
                does not resolve -- naming the connection and the reference, never
                a value.
        """
        self._secrets.require_declared(self._credential)
        try:
            return self._secrets.resolve(self._credential)
        except ConfigError as exc:
            if not self._required:
                return None
            # Located, never replayed: the connection and the reference name.
            _logger.debug(
                "http connection %s: required credential %s did not resolve",
                self._connection_name, self._configured,
            )
            raise ConfigError(
                f"Connection '{self._connection_name}' requires credential "
                f"{self._configured}, but it is unset or empty."
            ) from exc

    def on_request(self, request: Any) -> None:
        """Add the header when the credential resolves to a value."""
        value = self._value()
        if value is not None:
            request.http_request.headers[self._header] = f"{self._header_prefix}{value}"


class HttpConnection:
    """One configured HTTP endpoint, its corehttp client built once and shared."""

    def __init__(
        self,
        config: Any,
        ctx: Any = None,
        *,
        transport: Optional[HttpTransport] = None,
    ) -> None:
        """Hold a resolved ``provider: http`` record; build nothing yet.

        Args:
            config: A resolved ``connections[]`` record. Must carry ``name``,
                ``base_url`` and ``timeout_seconds``.
            ctx: Carried so the authentication value, a secret reference, can be
                read at each request.
            transport: A corehttp transport to send through instead of the one
                this connection would build -- the supported way to answer
                requests in a test. It is BORROWED: this connection never closes
                it.

        Raises:
            ConfigError: If a required field is missing or malformed, or auth is
                declared on a base URL that is not https.
        """
        name = str(_field(config, "name") or "").strip()
        if not name:
            raise ConfigError("connection: a connection config must carry a name.")
        base_url = str(_field(config, "base_url") or "").strip()
        if not base_url:
            raise ConfigError(f"connection '{name}': an http connection needs base_url.")
        timeout = _field(config, "timeout_seconds")
        if timeout is None or isinstance(timeout, bool):
            raise ConfigError(
                f"connection '{name}': an http connection needs timeout_seconds, "
                "so a stalled request cannot hang a run."
            )
        try:
            timeout_seconds = float(timeout)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"connection '{name}': timeout_seconds must be a number of seconds."
            ) from exc
        if timeout_seconds <= 0:
            raise ConfigError(f"connection '{name}': timeout_seconds must be positive.")
        verify = _field(config, "verify")
        if verify is None:
            verify = True
        elif isinstance(verify, str):
            verify = str(_authorized_ca_bundle(name, verify, ctx))
        elif not isinstance(verify, bool):
            raise ConfigError(
                f"connection '{name}': verify must be true, false or a CA-bundle path."
            )
        auth = _mapping(_field(config, "auth"))
        if auth:
            if not (str(auth.get("header") or "").strip() and auth.get("value")):
                raise ConfigError(
                    f"connection '{name}': auth needs both header and value."
                )
            prefix = auth.get("prefix")
            if prefix is not None and not str(prefix).strip():
                raise ConfigError(
                    f"connection '{name}': auth.prefix, when given, must not be empty."
                )
            if not isinstance(auth.get("required", True), bool):
                raise ConfigError(
                    f"connection '{name}': auth.required, when given, must be true or false."
                )
            # A credential is a declared secret reference, never a value: refused
            # here, as the connection is configured, rather than at first send.
            SecretReference.from_declaration(auth.get("value"), owner=f"connection '{name}' auth")
            if _origin(base_url)[0] != "https":
                raise ConfigError(
                    f"connection '{name}': auth is sent only over https; base_url "
                    f"is {redacted_url(base_url)}."
                )

        self._name = name
        self._config = config
        self._ctx = ctx
        self._base_url = base_url
        self._timeout_seconds = timeout_seconds
        self._verify = verify
        self._auth = auth
        self._supplied = transport
        self._client: Optional[PipelineClient] = None

    def __repr__(self) -> str:
        state = "open" if self._client is not None else "closed"
        return f"<HttpConnection {self._name} {redacted_url(self._base_url)} {state}>"

    # -- identity -----------------------------------------------------------

    @property
    def name(self) -> str:
        """The configured connection name. Immutable identity."""
        return self._name

    @property
    def provider(self) -> str:
        """Always ``http``: the provider this connection was declared with."""
        return "http"

    @property
    def llm(self) -> bool:
        """Never offered to a language model as a queryable connection."""
        return False

    @property
    def show_in_tree(self) -> bool:
        """Whether the Connections tree shows this connection (#1627).

        Its declaration's ``show_in_tree``, as a database connection's is read; absent
        means no -- an internal connection, still available to its applications.
        """
        return bool(_field(self._config, "show_in_tree"))

    @property
    def config(self) -> Any:
        """The resolved configuration this connection was built from."""
        return self._config

    @property
    def base_url(self) -> str:
        """The shared host and API prefix every request path is relative to."""
        return self._base_url

    @property
    def is_open(self) -> bool:
        """Whether a client is currently held."""
        return self._client is not None

    # -- lifecycle ----------------------------------------------------------

    def _open(self) -> PipelineClient:
        """Return the client, building it on first use.

        Building opens no socket. The policy list is exactly default headers
        and, where auth is declared, the credential -- no retry, logging, proxy
        or User-Agent.
        """
        if self._client is None:
            headers = {
                str(key): str(value)
                for key, value in _mapping(_field(self._config, "headers")).items()
            }
            policies: list[Any] = [HeadersPolicy(base_headers=headers)]
            if self._auth:
                prefix = self._auth.get("prefix")
                policies.append(_CredentialHeaderPolicy(
                    SecretResolver.for_context(self._ctx),
                    SecretReference.from_declaration(
                        self._auth["value"], owner=f"connection '{self._name}' auth"),
                    str(self._auth["header"]).strip(),
                    prefix=str(prefix).strip() if prefix is not None else None,
                    required=self._auth.get("required", True),
                    connection_name=self._name,
                    configured=str(self._auth["value"]),
                ))
            self._client = PipelineClient(
                self._base_url,
                transport=self._supplied or _new_transport(
                    timeout_seconds=self._timeout_seconds, verify=self._verify,
                ),
                policies=policies,
            )
        return self._client

    def close(self) -> None:
        """Close the client if one is held. Safe to call more than once.

        Owned by runtime shutdown, as a database connection's close is: this
        object is shared, and a consumer closing it would take the client away
        from every other holder. A supplied transport is borrowed: it is
        released, never closed.
        """
        client, self._client = self._client, None
        if client is None or self._supplied is not None:
            return
        try:
            client.close()
        except Exception:  # noqa: BLE001 -- a failed close must not mask shutdown.
            pass

    # -- corehttp's surface -------------------------------------------------

    def format_url(self, path: str, **kwargs: Any) -> str:
        """``path`` joined onto the base URL; an absolute URL passes through.

        Sends nothing.
        """
        return self._open().format_url(path, **kwargs)

    def _refuse(self, request: HttpRequest, why: str) -> ConfigError:
        """Log the refusal context and return the error to raise."""
        _logger.debug(
            "http connection %s: refused %s %s (%s)",
            self._name, request.method, redacted_url(request.url), why,
        )
        return ConfigError(
            f"connection '{self._name}': {request.method} "
            f"{redacted_url(request.url)} refused: {why}."
        )

    def send_request(
        self,
        request: HttpRequest,
        *,
        stream: bool = False,
        **kwargs: Any,
    ) -> HttpResponse:
        """Send one request and return the response, whatever its status.

        corehttp's own signature: per-call options (``connection_timeout``,
        ``read_timeout``, ``follow_redirects``, ...) go to corehttp unchanged.

        Args:
            request: A corehttp request with an absolute URL -- see
                :meth:`format_url`.
            stream: Return before the body is read; the caller iterates and
                closes the response, as corehttp's contract says.
            **kwargs: Per-call options, passed through.

        Returns:
            The response as it came back. A 4xx or 5xx -- and a 3xx not
            followed -- is returned, not raised.

        Raises:
            ConfigError: When auth is declared and the request would carry the
                credential outside the base URL's HTTPS origin, or asks to
                follow redirects (a custom credential header follows a redirect
                to any host).
            HttpTransportError: If the request could not be sent or no response
                came back. The corehttp error is its cause.
        """
        if self._auth:
            if _origin(request.url) != _origin(self._base_url):
                raise self._refuse(
                    request, "the credential is sent only to the base_url origin",
                )
            if kwargs.get("follow_redirects"):
                raise self._refuse(
                    request,
                    "an authenticated connection does not follow redirects",
                )
        _logger.debug(
            "http connection %s: %s %s",
            self._name, request.method, redacted_url(request.url),
        )
        try:
            return self._open().send_request(request, stream=stream, **kwargs)
        except (ServiceRequestError, ServiceResponseError) as exc:
            _logger.debug(
                "http connection %s: %s %s not answered (%s)",
                self._name, request.method, redacted_url(request.url),
                type(exc).__name__,
            )
            raise HttpTransportError(
                f"connection '{self._name}': {request.method} "
                f"{redacted_url(request.url)} was not answered "
                f"({type(exc).__name__})."
            ) from exc
