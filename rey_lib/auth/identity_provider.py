"""An OpenID Connect identity provider, reached through its governed connection (#1527).

An ``IdentityProvider`` owns what makes a provider trustworthy to Rey: its issuer
identity, its discovery document, its signing keys, and the validation of an ID
token it issued. It owns no transport. Every request -- discovery, signing keys,
the token endpoint -- goes through the ``HttpConnection`` the installation
declares for it, so TLS trust (``verify``), timeouts and the no-cookie, no-proxy
client are that connection's, and there is one outbound HTTP mechanism.

**The issuer is the connection's ``base_url``.** It is defined once, by the
connection, and the discovery document must answer exactly that issuer. Every
endpoint the document names must sit on that connection's origin; one that does
not is refused rather than reached some other way.

Nothing here knows which product the provider is. Rey Auth, Keycloak and any
other standards-compliant provider are the same object with a different
connection.

Authlib interprets the discovery document; joserfc validates signatures and
claims. Neither sends a request.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Mapping

from authlib.oidc.discovery import OpenIDProviderMetadata
from joserfc import jws, jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from rey_lib.errors.error_utils import AuthenticationError, ConfigError
from rey_lib.logs import AppLogger
from rey_lib.web_utils import HttpConnection, HttpRequest
from rey_lib.web_utils.connection import _origin

__all__ = ["IdentityProvider"]

_logger = AppLogger(__name__)

#: Where OpenID Connect Discovery 1.0 publishes the provider's metadata, relative
#: to the issuer with any trailing slash removed.
_DISCOVERY_PATH = "/.well-known/openid-configuration"

#: The endpoints this provider is reached at, each required to be on the
#: connection's origin.
_ENDPOINTS = ("authorization_endpoint", "token_endpoint", "jwks_uri")

#: Claims an ID token must carry (OpenID Connect Core 1.0, section 2).
_REQUIRED_CLAIMS = ("iss", "sub", "aud", "exp", "iat")


class IdentityProvider:
    """One OpenID Connect provider: issuer identity, discovery, keys, ID-token validation.

    Args:
        name: The provider's declared identity.
        connection: The installation's ``HttpConnection`` for this provider. Its
            ``base_url`` is the issuer.

    Raises:
        ConfigError: When the name is blank, or ``connection`` is not an
            ``HttpConnection``.
    """

    def __init__(self, *, name: str, connection: HttpConnection) -> None:
        self._name = str(name or "").strip()
        if not self._name:
            raise ConfigError("An identity provider is declared without a name.")
        if not isinstance(connection, HttpConnection):
            raise ConfigError(
                f"identity provider '{self._name}': its connection must be an http "
                f"connection; found {type(connection).__name__}."
            )
        self._connection = connection
        self._lock = threading.Lock()
        self._metadata: OpenIDProviderMetadata | None = None
        self._keys: KeySet | None = None

    def __repr__(self) -> str:
        return f"<IdentityProvider {self._name} {self.issuer}>"

    # -- identity -----------------------------------------------------------

    @property
    def name(self) -> str:
        """The provider's declared identity."""
        return self._name

    @property
    def issuer(self) -> str:
        """The issuer identifier: the connection's ``base_url``, defined there once."""
        return self._connection.base_url

    @property
    def connection(self) -> HttpConnection:
        """The governed connection every request to this provider goes through."""
        return self._connection

    # -- discovery ----------------------------------------------------------

    def metadata(self) -> OpenIDProviderMetadata:
        """The provider's discovery document, fetched once and validated.

        Validated three ways before it is kept: Authlib's OpenID Provider
        Metadata validation; its ``issuer`` equal to :attr:`issuer` exactly; and
        every endpoint Rey uses on the connection's origin.

        Raises:
            AuthenticationError: When the document is not answered, not JSON, not
                valid provider metadata, names another issuer, or puts an
                endpoint outside the connection's origin.
            HttpTransportError: When the request could not be sent.
        """
        with self._lock:
            if self._metadata is None:
                self._metadata = self._discover()
            return self._metadata

    def _discover(self) -> OpenIDProviderMetadata:
        """Fetch and validate the discovery document. Called under the lock."""
        url = self.issuer.rstrip("/") + _DISCOVERY_PATH
        _logger.debug("identity provider %s: reading discovery %s", self._name, url)
        document = self._get_json(url, "discovery document")
        metadata = OpenIDProviderMetadata(document)
        try:
            metadata.validate()
        except ValueError as exc:
            raise AuthenticationError(
                f"identity provider '{self._name}': the discovery document is not valid "
                f"OpenID Provider metadata: {exc}"
            ) from exc
        if metadata.get("issuer") != self.issuer:
            raise AuthenticationError(
                f"identity provider '{self._name}': discovery answers issuer "
                f"{metadata.get('issuer')!r}, not this provider's {self.issuer!r}."
            )
        for endpoint in _ENDPOINTS:
            self._require_own_origin(endpoint, str(metadata.get(endpoint) or ""))
        return metadata

    def endpoint(self, name: str) -> str:
        """One endpoint URL from the validated discovery document.

        Raises:
            AuthenticationError: When the document names no such endpoint.
        """
        value = str(self.metadata().get(name) or "")
        if not value:
            raise AuthenticationError(
                f"identity provider '{self._name}': discovery names no {name}."
            )
        return value

    def supports_pkce(self, method: str) -> bool:
        """Whether the provider declares support for this PKCE challenge method."""
        return method in (self.metadata().get("code_challenge_methods_supported") or [])

    # -- token endpoint -----------------------------------------------------

    def request_tokens(self, headers: Mapping[str, str], body: str) -> dict[str, Any]:
        """POST one prepared token request to the token endpoint; answer its JSON.

        The request is prepared -- client authentication included -- by the
        client that owns the credential; this sends it through the connection.

        Raises:
            AuthenticationError: When the endpoint does not answer 200 with a JSON
                object. An OAuth ``error`` code is named; nothing else from the
                body is repeated.
        """
        url = self.endpoint("token_endpoint")
        _logger.debug("identity provider %s: token request to %s", self._name, url)
        response = self._connection.send_request(
            HttpRequest("POST", url, headers=dict(headers), content=body),
        )
        answer = _json_object(response)
        if response.status_code != 200:
            # The provider's own code and description, which carry no credential (#3189).
            error = ": ".join(filter(None, (str(answer.get(key) or "") for key in
                                            ("error", "error_description")))) if answer else ""
            raise AuthenticationError(
                f"identity provider '{self._name}': the token endpoint answered "
                f"{response.status_code}{f' ({error})' if error else ''}."
            )
        if answer is None:
            raise AuthenticationError(
                f"identity provider '{self._name}': the token endpoint did not answer JSON."
            )
        return answer

    # -- ID tokens ----------------------------------------------------------

    def validate_id_token(self, id_token: str, *, client_id: str, nonce: str) -> dict[str, Any]:
        """The claims of an ID token this provider issued for ``client_id``, validated.

        Always validated in full: the signature against the provider's published
        signing keys, using only the algorithms its discovery declares (never
        ``none``); the issuer, exactly; the audience; ``azp`` when there are
        several audiences; expiry and issue time; the subject; and the nonce,
        which must equal the one the authorization request was made with. Nonce
        validation is protocol behaviour and is not optional.

        Raises:
            AuthenticationError: When any of those fails. The message names the
                check, never the token.
        """
        if not nonce:
            raise AuthenticationError(
                f"identity provider '{self._name}': an ID token is validated only "
                "against the nonce of the request it answers; none was given."
            )
        algorithms = [
            alg for alg in (self.metadata().get("id_token_signing_alg_values_supported") or [])
            if alg != "none"
        ]
        if not algorithms:
            raise AuthenticationError(
                f"identity provider '{self._name}': discovery declares no ID-token "
                "signing algorithm other than none."
            )
        try:
            token = jwt.decode(id_token, self._keys_for(id_token), algorithms=algorithms)
            registry = jwt.JWTClaimsRegistry(
                iss={"essential": True, "value": self.issuer},
                aud={"essential": True, "value": client_id},
                nonce={"essential": True, "value": nonce},
                **{claim: {"essential": True} for claim in _REQUIRED_CLAIMS
                   if claim not in ("iss", "aud")},
            )
            registry.validate(token.claims)
        except JoseError as exc:
            raise AuthenticationError(
                f"identity provider '{self._name}': the ID token failed validation "
                f"({type(exc).__name__})."
            ) from exc
        claims = dict(token.claims)
        audiences = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
        if len(audiences) > 1 and claims.get("azp") != client_id:
            raise AuthenticationError(
                f"identity provider '{self._name}': the ID token has several audiences "
                "and is not authorized for this client (azp)."
            )
        return claims

    def _keys_for(self, id_token: str) -> KeySet:
        """The signing keys, fetched again once when the token names an unknown key."""
        try:
            kid = jws.extract_compact(id_token.encode("ascii")).headers().get("kid")
        except (JoseError, UnicodeEncodeError, ValueError) as exc:
            raise AuthenticationError(
                f"identity provider '{self._name}': the ID token is not a compact JWS."
            ) from exc
        # Read before the lock: metadata() takes the same lock.
        url = self.endpoint("jwks_uri")
        with self._lock:
            if self._keys is None or (kid and not _has_kid(self._keys, kid)):
                self._keys = self._fetch_keys(url)
            return self._keys

    def _fetch_keys(self, url: str) -> KeySet:
        """Fetch the provider's signing keys from ``url``. Called under the lock."""
        _logger.debug("identity provider %s: reading signing keys %s", self._name, url)
        document = self._get_json(url, "signing keys")
        try:
            return KeySet.import_key_set(document)
        except (JoseError, ValueError) as exc:
            raise AuthenticationError(
                f"identity provider '{self._name}': its signing keys could not be read "
                f"({type(exc).__name__})."
            ) from exc

    # -- plumbing -----------------------------------------------------------

    def _require_own_origin(self, endpoint: str, url: str) -> None:
        """Refuse an endpoint the connection cannot reach: absent, or another origin."""
        if not url:
            raise AuthenticationError(
                f"identity provider '{self._name}': discovery names no {endpoint}."
            )
        if _origin(url) != _origin(self.issuer):
            raise AuthenticationError(
                f"identity provider '{self._name}': {endpoint} is not on the provider's "
                "connection origin, so it is not reached."
            )

    def _get_json(self, url: str, what: str) -> dict[str, Any]:
        """GET one JSON object through the connection."""
        response = self._connection.send_request(
            HttpRequest("GET", url, headers={"Accept": "application/json"}),
        )
        answer = _json_object(response)
        if response.status_code != 200 or answer is None:
            raise AuthenticationError(
                f"identity provider '{self._name}': its {what} answered "
                f"{response.status_code}, not a JSON object."
            )
        return answer


def _json_object(response: Any) -> dict[str, Any] | None:
    """A response body as a JSON object, or None when it is not one."""
    try:
        answer = json.loads(response.text())
    except ValueError:
        return None
    return answer if isinstance(answer, dict) else None


def _has_kid(keys: KeySet, kid: str) -> bool:
    """Whether a key set holds a key with this key id."""
    try:
        keys.get_by_kid(kid)
    except (JoseError, ValueError, KeyError):
        return False
    return True
