"""The libpq OAuth hook presents a user's bearer token through psycopg's own libpq (#1565).

The server here speaks just enough of the PostgreSQL protocol to ask for SASL
OAUTHBEARER and record what the client answers, then refuses the login. What is
proved is the client half of PostgreSQL 18 OAuth: that real psycopg, connecting
through the libpq it ships with, sends exactly the token presented for that connect
-- per thread, never another connect's, and none at all outside ``presenting``.
The server half (a validator accepting a Keycloak token) is proved against a real
PostgreSQL separately.
"""

from __future__ import annotations

import socket
import struct
import threading
from typing import Any

import psycopg
import pytest

from rey_lib.db.postgres_oauth import OAuthBearerHook, oauth_bearer_hook
from rey_lib.errors.error_utils import ConfigError

DISCOVERY = "https://auth.example.test/realms/rey/.well-known/openid-configuration"


class OAuthServer:
    """One listening socket answering every login with an OAUTHBEARER request."""

    def __init__(self) -> None:
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self.port = self._listener.getsockname()[1]
        self.answers: list[tuple[str, bytes]] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._login, args=(client,), daemon=True).start()

    @staticmethod
    def _read(client: socket.socket, size: int) -> bytes:
        data = b""
        while len(data) < size:
            part = client.recv(size - len(data))
            if not part:
                raise ConnectionError("client closed")
            data += part
        return data

    def _login(self, client: socket.socket) -> None:
        with client:
            try:
                length = struct.unpack("!I", self._read(client, 4))[0]
                startup = self._read(client, length - 4)
                fields = startup[4:].split(b"\x00")
                user = dict(zip(fields[0::2], fields[1::2])).get(b"user", b"").decode()
                mechanisms = b"OAUTHBEARER\x00\x00"
                client.sendall(b"R" + struct.pack("!II", 8 + len(mechanisms), 10) + mechanisms)
                kind = self._read(client, 1)
                body = self._read(client, struct.unpack("!I", self._read(client, 4))[0] - 4)
                if kind == b"p":
                    mechanism, rest = body.split(b"\x00", 1)
                    size = struct.unpack("!i", rest[:4])[0]
                    with self._lock:
                        self.answers.append((user, rest[4:4 + size] if size > 0 else b""))
                error = b"SFATAL\x00C28000\x00Mrefused by the test server\x00\x00"
                client.sendall(b"E" + struct.pack("!I", 4 + len(error)) + error)
            except (ConnectionError, OSError, struct.error):
                return

    def close(self) -> None:
        self._listener.close()


@pytest.fixture
def server() -> Any:
    one = OAuthServer()
    yield one
    one.close()


def _connect(server: OAuthServer, user: str) -> None:
    """Connect as ``user`` the way a PostgreSQL 18 OAuth login is made; the server refuses."""
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(host="127.0.0.1", port=server.port, dbname="rey_apps", user=user,
                        sslmode="disable", gssencmode="disable", connect_timeout=5,
                        oauth_issuer=DISCOVERY, oauth_client_id="rey_bff")


def _bearer(answer: bytes) -> str:
    """The token in an OAUTHBEARER initial response (RFC 7628)."""
    for pair in answer.split(b"\x01"):
        if pair.startswith(b"auth=Bearer "):
            return pair[len(b"auth=Bearer "):].decode()
    return ""


class TestThePresentedTokenIsSent:
    def test_psycopg_sends_exactly_the_presented_token(self, server: OAuthServer) -> None:
        with oauth_bearer_hook().presenting("token-of-rey-admin"):
            _connect(server, "rey_admin")

        ((user, answer),) = server.answers
        assert user == "rey_admin"
        assert answer.startswith(b"n,,\x01auth=Bearer ")
        assert _bearer(answer) == "token-of-rey-admin"

    def test_each_thread_presents_its_own_token(self, server: OAuthServer) -> None:
        def connect_as(user: str, token: str, start: threading.Barrier) -> None:
            with oauth_bearer_hook().presenting(token):
                start.wait()
                _connect(server, user)

        start = threading.Barrier(2)
        threads = [threading.Thread(target=connect_as, args=(user, f"token-of-{user}", start))
                   for user in ("rey_admin", "rey_developer")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert sorted((user, _bearer(answer)) for user, answer in server.answers) == [
            ("rey_admin", "token-of-rey_admin"), ("rey_developer", "token-of-rey_developer")]

    def test_a_connect_outside_presenting_sends_no_token(self, server: OAuthServer) -> None:
        oauth_bearer_hook().install()

        with pytest.raises(psycopg.OperationalError, match="user-defined OAuth flow failed"):
            psycopg.connect(host="127.0.0.1", port=server.port, dbname="rey_apps",
                            user="rey_admin", sslmode="disable", gssencmode="disable",
                            connect_timeout=5, oauth_issuer=DISCOVERY,
                            oauth_client_id="rey_bff")

        assert all(_bearer(answer) == "" for _, answer in server.answers)

    def test_the_token_is_released_after_the_connect(self, server: OAuthServer) -> None:
        hook = oauth_bearer_hook()
        with hook.presenting("token-released"):
            _connect(server, "rey_admin")

        assert hook._held == {}


class TestTheHookIsRefusedWhereItCannotWork:
    def test_an_empty_token_is_never_presented(self) -> None:
        with pytest.raises(ConfigError, match="empty token"):
            with oauth_bearer_hook().presenting(""):
                pass

    def test_a_libpq_before_18_is_refused(self) -> None:
        class Libpq16:
            def PQlibVersion(self) -> int:  # noqa: N802 -- libpq's own name
                return 160015

        with pytest.raises(ConfigError, match="libpq 18 or later"):
            OAuthBearerHook(Libpq16())

    def test_nothing_about_a_token_is_in_the_repr(self) -> None:
        hook = oauth_bearer_hook()
        with hook.presenting("secret-token-value"):
            assert "secret-token-value" not in repr(hook)
