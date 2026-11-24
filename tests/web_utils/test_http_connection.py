"""An HTTP endpoint is a Rey connection over corehttp (backlogs 670, 665, 666).

Declared in connections.yaml with ``provider: http``, resolved by name through
the same owner as a database connection, closed by the same shutdown. It builds
one corehttp client on first use with exactly two policies -- default headers
and the credential -- keeps no cookies, and never sends its credential outside
the HTTPS origin its base URL declares.

Synthetic only; nothing here reaches the network. Two kinds of test:
app-style tests answer requests through the public ``transport=`` boundary;
tests of the transport this module BUILDS replace its private HTTPX client
construction with one answered by ``httpx.MockTransport``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import httpx
import pytest
from corehttp.exceptions import ServiceRequestError, ServiceResponseError
from corehttp.rest import HttpRequest as CoreHttpRequest
from corehttp.rest import HttpResponse as CoreHttpResponse
from corehttp.runtime import PipelineClient
from corehttp.runtime.policies import HeadersPolicy
from corehttp.transport.httpx import HttpXTransport

import rey_lib.web_utils as web_utils
from rey_lib.config.config_paths import PathResolver
from rey_lib.db.connection import Connection, ConnectionOwner, shared_connection
from rey_lib.errors.error_utils import ConfigError, HttpTransportError
from rey_lib.web_utils import HttpConnection, HttpRequest, HttpResponse
from rey_lib.web_utils import connection as module

_SECRET = "synthetic-api-key"
_LOGGER = "rey_lib.web_utils.connection"

Handler = Callable[[httpx.Request], httpx.Response]


def _record(**overrides: Any) -> SimpleNamespace:
    """One resolved ``provider: http`` connections[] record."""
    fields: dict[str, Any] = {
        "name": "example",
        "provider": "http",
        "base_url": "https://api.example.test/v3/",
        "auth": SimpleNamespace(header="X-API-KEY", value="env.example_api_key"),
        "headers": SimpleNamespace(Accept="application/json"),
        "timeout_seconds": 30,
    }
    fields.update(overrides)
    return SimpleNamespace(**{k: v for k, v in fields.items() if v is not None})


def _ctx(*records: Any, config_path: str = "/installations/test/http.yaml") -> SimpleNamespace:
    """A context carrying connections and the env declaration the auth names."""
    return SimpleNamespace(
        config_path=config_path,
        connections=list(records),
        env=[SimpleNamespace(name="example_api_key", env_var="EXAMPLE_API_KEY")],
    )


def _trusted_ctx(root: Any) -> SimpleNamespace:
    """A context whose installation PathResolver allows ``root`` (#1527)."""
    ctx = _ctx()
    ctx.paths = PathResolver({"trust": Path(root).resolve()}, ["trust"])
    return ctx


def _echo(seen: list[httpx.Request]) -> Handler:
    """Answer with the path; status from ?status=, redirects for /hop paths."""
    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/setcookie"):
            return httpx.Response(200, headers={"Set-Cookie": "sid=abc; Path=/"})
        if path.endswith("/hop"):
            return httpx.Response(302, headers={"Location": "https://api.example.test/v3/landed"})
        if path.endswith("/big"):
            return httpx.Response(200, content=b"x" * 100_000)
        status = int(request.url.params.get("status", "200"))
        return httpx.Response(
            status, json={"echo": path}, headers={"Retry-After": "1"},
        )
    return answer


def _supplied(handler: Handler) -> HttpXTransport:
    """An app-style transport: public corehttp and HTTPX APIs only."""
    return HttpXTransport(client=httpx.Client(transport=httpx.MockTransport(handler)))


def _get(connection: HttpConnection, path: str, **kwargs: Any) -> HttpResponse:
    """Send one GET for ``path`` through the connection."""
    params = kwargs.pop("params", None)
    return connection.send_request(
        HttpRequest("GET", connection.format_url(path), params=params), **kwargs,
    )


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_API_KEY", _SECRET)


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The transport this module BUILDS, its HTTPX client answered by a mock."""
    seen: dict[str, Any] = {"requests": [], "clients": []}
    real = module._new_wire_client

    def built(**options: Any) -> httpx.Client:
        client = real(transport=httpx.MockTransport(_echo(seen["requests"])), **options)
        seen["clients"].append((options, client))
        return client

    monkeypatch.setattr(module, "_new_wire_client", built)
    return seen


@pytest.fixture
def app() -> tuple[list[httpx.Request], Callable[..., HttpConnection]]:
    """Connections answered through the public transport= boundary."""
    seen: list[httpx.Request] = []

    def connect(**overrides: Any) -> HttpConnection:
        return HttpConnection(
            _record(**overrides), ctx=_ctx(), transport=_supplied(_echo(seen)),
        )
    return seen, connect


class TestResolvedLikeAnyConnection:
    def test_the_owner_resolves_an_http_record_to_one_shared_object(self) -> None:
        owner = ConnectionOwner()
        ctx = _ctx(_record(), config_path="/installations/test/owner.yaml")

        first = owner.resolve(ctx, "example")

        assert isinstance(first, HttpConnection)
        assert owner.resolve(ctx, "example") is first

    def test_shared_connection_reaches_it(self) -> None:
        ctx = _ctx(_record(), config_path="/installations/test/shared.yaml")

        assert isinstance(shared_connection(ctx, "example"), HttpConnection)

    def test_a_database_record_is_still_a_database_connection(self) -> None:
        owner = ConnectionOwner()
        ctx = _ctx(SimpleNamespace(name="control", provider="postgres"))

        assert isinstance(owner.resolve(ctx, "control"), Connection)

    def test_it_answers_show_in_tree_from_its_declaration(self) -> None:
        """#1627: the Connections tree asks every available connection, HTTP ones included."""
        assert HttpConnection(_record()).show_in_tree is False
        assert HttpConnection(SimpleNamespace(**{**vars(_record()), "show_in_tree": True})
                              ).show_in_tree is True


class TestTheRecordContract:
    @pytest.mark.parametrize("missing", ["base_url", "timeout_seconds"])
    def test_a_record_missing_a_required_setting_is_refused(self, missing: str) -> None:
        with pytest.raises(ConfigError, match=missing):
            HttpConnection(_record(**{missing: None}))

    def test_auth_without_a_value_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="auth"):
            HttpConnection(_record(auth=SimpleNamespace(header="X-API-KEY")))

    def test_auth_on_a_plain_http_base_url_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="only over https"):
            HttpConnection(_record(base_url="http://api.example.test/v3/"))

    def test_the_owner_refuses_it_before_any_request(self) -> None:
        ctx = _ctx(
            _record(base_url="http://api.example.test/"),
            config_path="/installations/test/plain.yaml",
        )

        with pytest.raises(ConfigError, match="only over https"):
            ConnectionOwner().resolve(ctx, "example")

    def test_plain_http_without_auth_is_allowed(self) -> None:
        HttpConnection(_record(base_url="http://api.example.test/", auth=None))

    def test_an_empty_prefix_is_refused(self) -> None:
        auth = SimpleNamespace(header="Authorization", value="env.example_api_key", prefix=" ")

        with pytest.raises(ConfigError, match="prefix"):
            HttpConnection(_record(auth=auth))

    def test_a_missing_ca_bundle_is_refused(self, tmp_path: Any) -> None:
        with pytest.raises(ConfigError, match="CA bundle"):
            HttpConnection(_record(verify=str(tmp_path / "absent.pem")),
                           ctx=_trusted_ctx(tmp_path))

    def test_a_present_ca_bundle_reaches_the_client(
        self, tmp_path: Any, wire: dict[str, Any],
    ) -> None:
        bundle = tmp_path / "ca.pem"
        bundle.write_text("synthetic")

        connection = HttpConnection(_record(verify=str(bundle)), ctx=_trusted_ctx(tmp_path))
        connection.format_url("x")

        assert wire["clients"][0][0]["verify"] == str(bundle.resolve())

    def test_a_ca_bundle_outside_the_allowed_roots_is_refused(self, tmp_path: Any) -> None:
        allowed, elsewhere = tmp_path / "trust", tmp_path / "elsewhere"
        allowed.mkdir()
        elsewhere.mkdir()
        bundle = elsewhere / "ca.pem"
        bundle.write_text("synthetic")

        with pytest.raises(ConfigError, match="does not authorize"):
            HttpConnection(_record(verify=str(bundle)), ctx=_trusted_ctx(allowed))

    def test_a_ca_bundle_reached_through_a_traversal_is_refused(self, tmp_path: Any) -> None:
        allowed = tmp_path / "trust"
        allowed.mkdir()
        (tmp_path / "ca.pem").write_text("synthetic")

        with pytest.raises(ConfigError, match="does not authorize"):
            HttpConnection(_record(verify=str(allowed / ".." / "ca.pem")),
                           ctx=_trusted_ctx(allowed))

    def test_a_ca_bundle_needs_an_installation_path_authority(self, tmp_path: Any) -> None:
        bundle = tmp_path / "ca.pem"
        bundle.write_text("synthetic")

        with pytest.raises(ConfigError, match="PathResolver"):
            HttpConnection(_record(verify=str(bundle)), ctx=_ctx())

    @pytest.mark.parametrize("verify", [True, False])
    def test_a_boolean_verify_needs_no_path_authority(
        self, verify: bool, wire: dict[str, Any],
    ) -> None:
        HttpConnection(_record(verify=verify), ctx=_ctx()).format_url("x")

        assert wire["clients"][0][0]["verify"] is verify

    @pytest.mark.parametrize("verify", [1, "  "])
    def test_a_malformed_verify_is_refused(self, verify: Any) -> None:
        with pytest.raises(ConfigError, match="verify"):
            HttpConnection(_record(verify=verify))


class TestTheBuiltTransport:
    def test_nothing_is_built_before_first_use(self, wire: dict[str, Any]) -> None:
        connection = HttpConnection(_record(), ctx=_ctx())

        assert not connection.is_open
        assert wire["clients"] == []

    def test_one_client_is_built_and_reused(self, wire: dict[str, Any]) -> None:
        connection = HttpConnection(_record(), ctx=_ctx())

        for path in ("a", "b", "c"):
            _get(connection, path)

        assert len(wire["clients"]) == 1
        assert len(wire["requests"]) == 3

    def test_its_settings(self, wire: dict[str, Any]) -> None:
        connection = HttpConnection(_record(verify=False), ctx=_ctx())

        _get(connection, "mapping")

        options, _client = wire["clients"][0]
        assert options["verify"] is False
        assert options["trust_env"] is False
        assert options["follow_redirects"] is False
        sent = wire["requests"][0]
        assert str(sent.url) == "https://api.example.test/v3/mapping"
        assert sent.headers["Accept"] == "application/json"
        assert sent.extensions["timeout"]["connect"] == 30.0
        assert sent.extensions["timeout"]["read"] == 30.0

    def test_tls_verification_is_on_by_default(self, wire: dict[str, Any]) -> None:
        HttpConnection(_record(), ctx=_ctx()).format_url("x")

        assert wire["clients"][0][0]["verify"] is True

    def test_an_environment_proxy_is_not_inherited(
        self, wire: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")

        response = _get(HttpConnection(_record(), ctx=_ctx()), "x")

        assert response.status_code == 200
        assert len(wire["requests"]) == 1

    def test_it_keeps_no_cookies(self, wire: dict[str, Any]) -> None:
        connection = HttpConnection(_record(), ctx=_ctx())

        _get(connection, "setcookie")
        _get(connection, "next")

        assert "cookie" not in wire["requests"][1].headers
        assert len(wire["clients"][0][1].cookies.jar) == 0

    def test_an_explicit_cookie_header_is_still_sent(self, wire: dict[str, Any]) -> None:
        connection = HttpConnection(_record(), ctx=_ctx())

        connection.send_request(HttpRequest(
            "GET", connection.format_url("x"), headers={"Cookie": "chosen=1"},
        ))

        assert wire["requests"][0].headers["cookie"] == "chosen=1"


class TestOwnership:
    def test_close_before_first_request_is_a_no_op(self, wire: dict[str, Any]) -> None:
        connection = HttpConnection(_record(), ctx=_ctx())

        connection.close()

        assert not connection.is_open
        assert wire["clients"] == []

    def test_the_built_transport_is_owned_and_closed(self, wire: dict[str, Any]) -> None:
        connection = HttpConnection(_record(), ctx=_ctx())
        _get(connection, "x")

        connection.close()
        connection.close()

        assert not connection.is_open
        assert wire["clients"][0][1].is_closed

    def test_the_owner_closes_the_built_transport(self, wire: dict[str, Any]) -> None:
        owner = ConnectionOwner()
        connection = owner.resolve(
            _ctx(_record(), config_path="/installations/test/close.yaml"), "example",
        )
        _get(connection, "x")

        owner.close()

        assert not connection.is_open
        assert wire["clients"][0][1].is_closed

    def test_a_send_after_close_builds_a_fresh_client(self, wire: dict[str, Any]) -> None:
        connection = HttpConnection(_record(), ctx=_ctx())
        _get(connection, "x")
        connection.close()

        _get(connection, "y")

        assert len(wire["clients"]) == 2

    def test_a_supplied_transport_is_borrowed_never_closed(self) -> None:
        seen: list[httpx.Request] = []
        wire_client = httpx.Client(transport=httpx.MockTransport(_echo(seen)))
        transport = HttpXTransport(client=wire_client)
        connection = HttpConnection(_record(), ctx=_ctx(), transport=transport)
        _get(connection, "x")

        connection.close()
        connection.close()

        assert not connection.is_open
        assert not wire_client.is_closed
        _get(connection, "again")
        assert len(seen) == 2
        assert transport.client is wire_client

    def test_a_supplied_transport_means_nothing_is_built(
        self, wire: dict[str, Any], app: Any,
    ) -> None:
        seen, connect = app

        _get(connect(), "x")

        assert wire["clients"] == []
        assert len(seen) == 1


class TestTheSendSurface:
    def test_a_received_status_is_returned_not_raised(self, app: Any) -> None:
        _seen, connect = app

        for status in (200, 404, 500):
            response = _get(connect(), "x", params={"status": str(status)})
            assert isinstance(response, CoreHttpResponse)
            assert response.status_code == status
            assert response.json() == {"echo": "/v3/x"}
            assert response.headers["retry-after"] == response.headers["Retry-After"] == "1"

    def test_a_large_body_streams(self, app: Any) -> None:
        _seen, connect = app

        response = _get(connect(), "big", stream=True)
        received = sum(len(chunk) for chunk in response.iter_bytes())
        response.close()

        assert received == 100_000

    def test_per_call_timeouts_reach_the_wire(self, app: Any) -> None:
        seen, connect = app

        _get(connect(), "x", connection_timeout=2, read_timeout=5)

        assert seen[0].extensions["timeout"]["connect"] == 2
        assert seen[0].extensions["timeout"]["read"] == 5

    def test_a_redirect_is_returned_by_default(self, wire: dict[str, Any]) -> None:
        response = _get(HttpConnection(_record(auth=None), ctx=_ctx()), "hop")

        assert response.status_code == 302
        assert len(wire["requests"]) == 1

    def test_an_unauthenticated_call_may_follow_redirects(self, app: Any) -> None:
        seen, connect = app

        response = _get(connect(auth=None), "hop", follow_redirects=True)

        assert response.status_code == 200
        assert [str(one.url) for one in seen] == [
            "https://api.example.test/v3/hop", "https://api.example.test/v3/landed",
        ]


class TestPolicies:
    @staticmethod
    def _policies(connection: HttpConnection) -> list[type]:
        client = connection._open()
        return [
            type(getattr(node, "_policy", node))
            for node in client.pipeline._impl_policies
            if type(node).__name__ != "_TransportRunner"
        ]

    def test_exactly_headers_and_credential(self, app: Any) -> None:
        _seen, connect = app

        assert self._policies(connect()) == [HeadersPolicy, module._CredentialHeaderPolicy]

    def test_a_literal_credential_is_refused_as_the_connection_is_configured(self) -> None:
        """A credential is a declared secret reference, never a value (#1532)."""
        auth = SimpleNamespace(header="X-API-KEY", value="literal-api-key")

        with pytest.raises(ConfigError) as raised:
            HttpConnection(_record(auth=auth), ctx=_ctx())

        assert "literal-api-key" not in str(raised.value)

    def test_a_credential_store_reference_is_resolved_from_the_store(
        self, app: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No HttpConnection code knows which source a credential comes from."""
        from rey_lib.secrets import CredentialStore, credential_store as runtime_store
        from tests.secrets.test_secrets import MemoryBackend

        store = CredentialStore(MemoryBackend())
        store.set("rey-test", "example", "from-the-store")
        monkeypatch.setattr("rey_lib.secrets.secret_resolver.credential_store", lambda: store)
        seen, connect = app
        auth = SimpleNamespace(header="X-API-KEY", value=SimpleNamespace(
            source="credential_store", service="rey-test", account="example"))

        _get(connect(auth=auth), "x")

        assert seen[0].headers["X-API-KEY"] == "from-the-store"
        assert runtime_store() is not store

    def test_only_headers_when_no_auth_is_declared(self, app: Any) -> None:
        _seen, connect = app

        assert self._policies(connect(auth=None)) == [HeadersPolicy]

    def test_a_retryable_status_is_sent_once(self, app: Any) -> None:
        seen, connect = app

        response = _get(connect(), "x", params={"status": "503"})

        assert response.status_code == 503
        assert len(seen) == 1

    def test_no_corehttp_user_agent_is_sent(self, app: Any) -> None:
        seen, connect = app

        _get(connect(), "x")

        assert "python-core" not in seen[0].headers.get("User-Agent", "")


def _optional_auth(**extra: Any) -> SimpleNamespace:
    """An auth block whose credential the connection does not require."""
    return SimpleNamespace(header="X-API-KEY", value="env.example_api_key", required=False, **extra)


class TestAnOptionalCredential:
    """auth.required: false -- sent while its variable is set, omitted while it is not."""

    def test_a_set_variable_is_sent(self, app: Any) -> None:
        seen, connect = app

        _get(connect(auth=_optional_auth()), "x")

        assert seen[0].headers["X-API-KEY"] == _SECRET

    def test_an_unset_variable_sends_the_request_without_the_header(
        self, app: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen, connect = app
        monkeypatch.delenv("EXAMPLE_API_KEY")

        response = _get(connect(auth=_optional_auth()), "x")

        assert response.status_code == 200
        assert "X-API-KEY" not in seen[0].headers

    def test_an_empty_variable_is_unset(
        self, app: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen, connect = app
        monkeypatch.setenv("EXAMPLE_API_KEY", "")

        _get(connect(auth=_optional_auth()), "x")

        assert "X-API-KEY" not in seen[0].headers

    def test_presence_is_decided_at_each_request(
        self, app: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Absent, added, removed -- one connection, no restart, no cache."""
        seen, connect = app
        connection = connect(auth=_optional_auth())
        monkeypatch.delenv("EXAMPLE_API_KEY")
        _get(connection, "one")
        monkeypatch.setenv("EXAMPLE_API_KEY", _SECRET)
        _get(connection, "two")
        monkeypatch.delenv("EXAMPLE_API_KEY")
        _get(connection, "three")

        assert [request.headers.get("X-API-KEY") for request in seen] == [None, _SECRET, None]

    def test_a_prefix_is_sent_only_with_a_value(
        self, app: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen, connect = app
        auth = SimpleNamespace(
            header="Authorization", value="env.example_api_key", prefix="Bearer", required=False,
        )
        connection = connect(auth=auth)
        _get(connection, "x")
        monkeypatch.delenv("EXAMPLE_API_KEY")
        _get(connection, "y")

        assert seen[0].headers["Authorization"] == f"Bearer {_SECRET}"
        assert "Authorization" not in seen[1].headers

    def test_an_undeclared_reference_is_still_refused(self, app: Any) -> None:
        """Optional covers an unset variable, not a configuration mistake."""
        _seen, connect = app
        auth = SimpleNamespace(header="X-API-KEY", value="env.nobody_declared", required=False)

        with pytest.raises(ConfigError, match="nobody_declared"):
            _get(connect(auth=auth), "x")

    def test_an_optional_credential_still_stays_in_its_origin(self, app: Any) -> None:
        seen, connect = app

        with pytest.raises(ConfigError, match="base_url origin"):
            connect(auth=_optional_auth()).send_request(
                HttpRequest("GET", "https://other.example.test/v3/x"),
            )
        assert seen == []


class TestARequiredCredential:
    """auth.required omitted or true -- an unset variable fails before any request."""

    @pytest.mark.parametrize("required", [None, True])
    def test_an_unset_variable_fails_naming_connection_and_reference(
        self, required: Any, app: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen, connect = app
        monkeypatch.delenv("EXAMPLE_API_KEY")
        fields = {"header": "X-API-KEY", "value": "env.example_api_key"}
        if required is not None:
            fields["required"] = required

        with pytest.raises(ConfigError) as caught:
            _get(connect(auth=SimpleNamespace(**fields)), "x")

        assert "Connection 'example' requires credential env.example_api_key" in str(caught.value)
        assert seen == []

    def test_the_failure_carries_no_value(
        self, app: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _seen, connect = app
        monkeypatch.setenv("EXAMPLE_API_KEY", "")

        with pytest.raises(ConfigError) as caught:
            _get(connect(), "x")

        assert _SECRET not in str(caught.value)
        assert _SECRET not in str(caught.value.__cause__)

    def test_required_must_be_a_boolean(self) -> None:
        auth = SimpleNamespace(header="X-API-KEY", value="env.example_api_key", required="no")

        with pytest.raises(ConfigError, match="auth.required"):
            HttpConnection(_record(auth=auth), ctx=_ctx())


class TestTheSecret:
    def test_the_auth_header_carries_the_resolved_value(self, app: Any) -> None:
        seen, connect = app

        _get(connect(), "x")

        assert seen[0].headers["X-API-KEY"] == _SECRET

    def test_a_prefix_is_sent_before_the_value(self, app: Any) -> None:
        seen, connect = app
        auth = SimpleNamespace(header="Authorization", value="env.example_api_key", prefix="Bearer")

        _get(connect(auth=auth), "x")

        assert seen[0].headers["Authorization"] == f"Bearer {_SECRET}"

    def test_the_value_is_resolved_at_each_request(
        self, app: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen, connect = app
        connection = connect()
        _get(connection, "x")

        monkeypatch.setenv("EXAMPLE_API_KEY", "rotated-key")
        _get(connection, "y")

        assert seen[1].headers["X-API-KEY"] == "rotated-key"

    def test_the_value_is_held_nowhere(self, wire: dict[str, Any]) -> None:
        record = _record()
        connection = HttpConnection(record, ctx=_ctx())
        _get(connection, "x")

        held = {k: v for k, v in vars(connection).items() if k != "_client"}
        assert _SECRET not in repr(held)
        assert _SECRET not in repr(connection)
        assert record.auth.value == "env.example_api_key"
        options, client = wire["clients"][0]
        assert _SECRET not in repr(options)
        assert _SECRET not in repr(dict(client.headers))
        policy = next(
            getattr(node, "_policy", node) for node in connection._open().pipeline._impl_policies
            if type(getattr(node, "_policy", node)).__name__ == "_CredentialHeaderPolicy")
        assert _SECRET not in repr(policy)
        assert _SECRET not in repr(vars(policy))


class TestTheCredentialStaysInItsOrigin:
    @pytest.mark.parametrize("url", [
        "https://other.example.test/v3/x",
        "https://api.example.test:8443/v3/x",
        "http://api.example.test/v3/x",
        "http://api.example.test:443/v3/x",
    ])
    def test_another_origin_is_refused_before_send(self, url: str, app: Any) -> None:
        seen, connect = app

        with pytest.raises(ConfigError, match="base_url origin"):
            connect().send_request(HttpRequest("GET", url))

        assert seen == []

    @pytest.mark.parametrize("url", [
        "https://api.example.test/other/path",
        "https://API.Example.test:443/v3/x",
    ])
    def test_the_same_origin_is_allowed(self, url: str, app: Any) -> None:
        seen, connect = app

        connect().send_request(HttpRequest("GET", url))

        assert len(seen) == 1

    def test_an_authenticated_call_may_not_follow_redirects(self, app: Any) -> None:
        seen, connect = app

        with pytest.raises(ConfigError, match="does not follow redirects"):
            _get(connect(), "hop", follow_redirects=True)

        assert seen == []

    def test_its_redirect_is_returned_not_followed(self, wire: dict[str, Any]) -> None:
        response = _get(HttpConnection(_record(), ctx=_ctx()), "hop")

        assert response.status_code == 302
        assert len(wire["requests"]) == 1

    def test_an_unauthenticated_connection_may_go_anywhere(self, app: Any) -> None:
        seen, connect = app

        connect(auth=None).send_request(HttpRequest("GET", "https://other.example.test/x"))

        assert len(seen) == 1


class TestFailures:
    @pytest.mark.parametrize("failure, cause", [
        (httpx.ConnectError, ServiceRequestError),
        (httpx.ReadTimeout, ServiceResponseError),
    ])
    def test_a_transport_failure_raises_http_transport_error(
        self, failure: type[httpx.HTTPError], cause: type[Exception],
    ) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise failure("refused", request=request)

        connection = HttpConnection(_record(), ctx=_ctx(), transport=_supplied(refuse))

        with pytest.raises(HttpTransportError, match="was not answered") as raised:
            _get(connection, "x", params={"token": "q-secret"})
        assert isinstance(raised.value.__cause__, cause)
        assert "q-secret" not in str(raised.value)


class TestLogging:
    def test_intent_is_logged_as_metadata_only(
        self, wire: dict[str, Any], caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=_LOGGER)
        connection = HttpConnection(_record(), ctx=_ctx())

        connection.send_request(HttpRequest(
            "POST", "https://user:pw@api.example.test/v3/mapping?token=q-secret#frag",
            headers={"X-Extra": "h-secret"}, json={"body": "b-secret"},
        ))

        lines = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
        assert lines == ["http connection example: POST https://api.example.test/v3/mapping"]

    def test_nothing_sensitive_reaches_any_record(
        self, wire: dict[str, Any], caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)

        HttpConnection(_record(), ctx=_ctx()).send_request(HttpRequest(
            "POST", "https://api.example.test/v3/mapping?token=q-secret",
            headers={"X-Extra": "h-secret"}, json={"body": "b-secret"},
        ))

        for text in (r.getMessage() for r in caplog.records if r.name == _LOGGER):
            for secret in (_SECRET, "q-secret", "h-secret", "b-secret", "echo"):
                assert secret not in text

    def test_a_refusal_is_logged_before_it_is_raised(
        self, app: Any, caplog: pytest.LogCaptureFixture,
    ) -> None:
        _seen, connect = app
        caplog.set_level(logging.DEBUG, logger=_LOGGER)

        with pytest.raises(ConfigError):
            connect().send_request(HttpRequest("GET", "https://other.example.test/x?k=q-secret"))

        lines = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
        assert lines == [
            "http connection example: refused GET https://other.example.test/x "
            "(the credential is sent only to the base_url origin)",
        ]

    def test_an_unanswered_request_is_logged_before_it_is_raised(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        caplog.set_level(logging.DEBUG, logger=_LOGGER)
        connection = HttpConnection(_record(), ctx=_ctx(), transport=_supplied(refuse))

        with pytest.raises(HttpTransportError):
            _get(connection, "x", params={"token": "q-secret"})

        lines = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
        assert lines[-1] == (
            "http connection example: GET https://api.example.test/v3/x "
            "not answered (ServiceRequestError)"
        )


class TestThePublicSurface:
    def test_the_exports(self) -> None:
        assert web_utils.__all__ == ["HttpConnection", "HttpRequest", "HttpResponse"]
        assert HttpRequest is CoreHttpRequest
        assert HttpResponse is CoreHttpResponse

    def test_no_public_member_is_an_httpx_or_client_object(self, app: Any) -> None:
        _seen, connect = app
        connection = connect()
        _get(connection, "x")

        assert not hasattr(connection, "client")
        assert not hasattr(connection, "request")
        for name in dir(connection):
            if name.startswith("_"):
                continue
            value = getattr(connection, name)
            if callable(value):
                continue
            assert not type(value).__module__.startswith(("httpx", "corehttp"))
            assert not isinstance(value, PipelineClient)


@pytest.mark.filterwarnings("error:Use 'content=<.*:DeprecationWarning")
class TestOwnedRequestBodies:
    @pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
    @pytest.mark.parametrize("body,content_type", [
        ({"json": {"label": "caf\u00e9", "jobs": [1, 2]}}, "application/json"),
        ({"content": b"raw\x00bytes"}, None),
        ({"content": "plain text"}, None),
        ({"data": {"name": "a b", "value": "x&y"}}, "application/x-www-form-urlencoded"),
    ], ids=["json", "bytes", "text", "form"])
    def test_owned_transport_preserves_body_and_headers_without_deprecation(
        self, wire, stream, body, content_type,
    ):
        import json
        from urllib.parse import parse_qs
        connection = HttpConnection(_record(), ctx=_ctx())
        request = HttpRequest("POST", connection.format_url("mapping"), **body)
        response = connection.send_request(request, stream=stream)
        try:
            [sent] = wire["requests"]
            if "json" in body:
                assert json.loads(sent.content) == body["json"]
            elif "content" in body:
                value = body["content"]
                assert sent.content == (value.encode() if isinstance(value, str) else value)
            else:
                assert parse_qs(sent.content.decode()) == {k: [v] for k, v in body["data"].items()}
            if content_type:
                assert sent.headers["Content-Type"].startswith(content_type)
            assert sent.headers["X-API-KEY"] == _SECRET
        finally:
            response.close()
            connection.close()

    def test_multipart_fields_and_file_content_are_preserved(self, wire):
        connection = HttpConnection(_record(), ctx=_ctx())
        response = connection.send_request(HttpRequest("POST", connection.format_url("upload"),
            data={"description": "a file"}, files={"upload": ("sample.txt", b"file bytes", "text/plain")}))
        try:
            [sent] = wire["requests"]
            assert sent.headers["Content-Type"].startswith("multipart/form-data; boundary=")
            assert b'name="description"' in sent.content and b"a file" in sent.content
            assert b'filename="sample.txt"' in sent.content and b"file bytes" in sent.content
        finally:
            response.close()
            connection.close()
