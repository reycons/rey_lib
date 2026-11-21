"""Resolution at the point of use, through the one resolver (#1532).

Configuration names a secret; the subsystem that needs the value has the shared
``SecretResolver`` resolve it as it uses it. These prove both halves: that an
env reference is read the one way it is meant to be read, and that each migrated
consumer resolves only the field it is about to use, only when it uses it.

Every assertion names environment variables and compares against values this
test process set itself. Nothing here depends on a real credential.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rey_lib.config.config_context import build_ctx_from_path
from rey_lib.config.config_loader import dump_yaml
from rey_lib.errors.error_utils import ConfigError
from rey_lib.secrets import SecretReference, SecretResolver

DIRECT_VAR = "REY_TEST_DIRECT_SECRET"
NESTED_VAR = "REY_TEST_NESTED_SECRET"
USER_VAR = "REY_TEST_USER"
KEY_VAR = "REY_TEST_API_KEY"

# The declaration name differs from the variable it names, which is what makes
# these tests able to tell the two apart.
DIRECT_DECLARATION = "direct_secret"

PACKAGE = Path(__file__).resolve().parent.parent / "rey_lib"


@pytest.fixture()
def ctx(tmp_path: Path):
    """A finalized context using both spellings of a reference."""
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(dump_yaml({
        "app": "test_app",
        "env": [
            {"name": DIRECT_DECLARATION, "env_var": DIRECT_VAR},
            {"name": USER_VAR, "env_var": USER_VAR},
            {"name": KEY_VAR, "env_var": KEY_VAR},
        ],
        "connections": [{
            "name": "primary",
            "provider": "postgres",
            "host": "db.example.internal",
            "port": 5432,
            "database": "reporting",
            "username": "reporting_reader",
            "user": "reporting_reader",
            "password": f"env.{DIRECT_DECLARATION}",
            "authentication": {"type": "sql_server"},
            "driver": "ODBC Driver 17 for SQL Server",
        }],
        "llm_profiles": [{
            "name": "hosted",
            "provider": "openai",
            "model": "gpt-4o",
            "api_key": f"env.{KEY_VAR}",
        }],
        "ftp_site": {
            "host": "files.example.internal",
            "port": 21,
            "protocol": "ftp",
            "user": f"env.{USER_VAR}",
            "env": {"password": NESTED_VAR},
        },
    }), encoding="utf-8")
    return build_ctx_from_path(config / "config.yaml", app_name="test_app")


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch):
    for name in (DIRECT_VAR, NESTED_VAR, USER_VAR, KEY_VAR):
        monkeypatch.setenv(name, f"value-of-{name}")
    return monkeypatch


def connection(ctx: Any):
    return ctx.connections[0]


def resolve(ctx: Any, declared: Any) -> str:
    """One declared reference, resolved through the shared contract."""
    return SecretResolver.for_context(ctx).resolve(
        SecretReference.from_declaration(declared, owner="test"))


# -- the resolver ------------------------------------------------------------

@pytest.mark.parametrize("value", ["plain-text", "", 5432, None, True, ["env.x"]])
def test_an_ordinary_value_in_a_field_that_permits_one_is_returned_as_it_is(
    ctx: Any, value: Any,
) -> None:
    """Only through the call that a field permitting either makes."""
    resolver = SecretResolver.for_context(ctx)
    assert resolver.resolve_literal_or_reference(value, owner="test") == value


@pytest.mark.parametrize("value", ["plain-text", 5432, True])
def test_a_literal_in_a_secret_field_is_refused(ctx: Any, value: Any) -> None:
    with pytest.raises(ConfigError):
        SecretResolver.for_context(ctx).resolve_optional(value, owner="test password")


@pytest.mark.parametrize("value", ["", "   ", None])
def test_an_empty_secret_field_means_no_credential(ctx: Any, value: Any) -> None:
    assert SecretResolver.for_context(ctx).resolve_optional(value, owner="test") is None


def test_a_direct_reference_resolves_through_its_declaration(ctx: Any) -> None:
    assert resolve(ctx, connection(ctx).password) == f"value-of-{DIRECT_VAR}"


def test_the_suffix_is_a_declaration_name_and_not_a_variable_name(
    ctx: Any, environment: pytest.MonkeyPatch,
) -> None:
    """The one way a reference is read.

    A variable named after the declaration rather than the declared env_var
    must not be picked up: that would be a second way to read a reference, and
    whichever one answered first would decide.
    """
    environment.setenv(DIRECT_DECLARATION, "value-of-the-wrong-variable")
    assert resolve(ctx, connection(ctx).password) == f"value-of-{DIRECT_VAR}"


def test_a_normalized_nested_reference_resolves_the_same_way(ctx: Any) -> None:
    """The nested spelling arrives as a declaration like any other."""
    assert ctx.ftp_site.password == f"env.{NESTED_VAR}"
    assert resolve(ctx, ctx.ftp_site.password) == f"value-of-{NESTED_VAR}"


def test_an_undeclared_reference_is_refused(ctx: Any) -> None:
    with pytest.raises(ConfigError, match="not declared"):
        resolve(ctx, "env.never_declared")


def test_a_missing_variable_fails_at_use_and_names_itself(
    ctx: Any, environment: pytest.MonkeyPatch,
) -> None:
    """Not during the build, and not as an empty string."""
    environment.delenv(DIRECT_VAR, raising=False)
    with pytest.raises(ConfigError, match=DIRECT_VAR):
        resolve(ctx, connection(ctx).password)


def test_a_changed_variable_is_seen_by_the_next_call(
    ctx: Any, environment: pytest.MonkeyPatch,
) -> None:
    """Nothing is cached, so a rotated credential needs no restart."""
    reference = connection(ctx).password
    assert resolve(ctx, reference) == f"value-of-{DIRECT_VAR}"
    environment.setenv(DIRECT_VAR, "rotated")
    assert resolve(ctx, reference) == "rotated"


def test_resolving_leaves_the_context_holding_the_reference(ctx: Any) -> None:
    """The value goes to the caller and nowhere else."""
    resolve(ctx, connection(ctx).password)
    resolve(ctx, ctx.ftp_site.password)
    assert connection(ctx).password == f"env.{DIRECT_DECLARATION}"
    assert ctx.ftp_site.password == f"env.{NESTED_VAR}"


def test_a_declared_reference_is_declared(ctx: Any) -> None:
    """The declaration name, not the variable name, decides."""
    resolver = SecretResolver.for_context(ctx)
    assert resolver.declares(SecretReference.from_declaration(
        f"env.{DIRECT_DECLARATION}", owner="test")) is True
    assert resolver.declares(SecretReference.from_declaration(
        f"env.{DIRECT_VAR}", owner="test")) is False


def test_declared_does_not_depend_on_the_variable_being_set(
    ctx: Any, environment: pytest.MonkeyPatch,
) -> None:
    """It reads no environment: an unset variable is still declared."""
    environment.delenv(DIRECT_VAR)
    reference = SecretReference.from_declaration(f"env.{DIRECT_DECLARATION}", owner="test")

    assert SecretResolver.for_context(ctx).declares(reference) is True
    with pytest.raises(ConfigError, match=DIRECT_VAR):
        SecretResolver.for_context(ctx).resolve(reference)


def test_a_context_without_an_env_block_declares_nothing() -> None:
    reference = SecretReference.from_declaration(f"env.{DIRECT_DECLARATION}", owner="test")
    assert SecretResolver.for_context(SimpleNamespace()).declares(reference) is False


# -- the consumers -----------------------------------------------------------

def _no_driver(monkeypatch: pytest.MonkeyPatch, opened: dict[str, Any]) -> None:
    """Stand in for the database driver, recording what a connection was opened with."""
    monkeypatch.setitem(
        __import__("sys").modules, "rey_lib.db._sqlalchemy",
        SimpleNamespace(open_connection=lambda *a, **kw: opened.update(kw) or "connection"),
    )


def test_postgres_resolves_the_password_as_it_opens_the_connection(
    ctx: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rey_lib.db import postgres_utils

    opened: dict[str, Any] = {}
    monkeypatch.setattr(postgres_utils, "_psycopg", lambda: None)
    _no_driver(monkeypatch, opened)

    assert postgres_utils.get_connection(connection(ctx), ctx=ctx) == "connection"
    assert opened["password"] == f"value-of-{DIRECT_VAR}"
    # And the configuration it came from is unchanged.
    assert connection(ctx).password == f"env.{DIRECT_DECLARATION}"


def test_postgres_refuses_a_literal_password_and_never_repeats_it(
    ctx: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rey_lib.db import postgres_utils

    monkeypatch.setattr(postgres_utils, "_psycopg", lambda: None)
    _no_driver(monkeypatch, {})
    literal = SimpleNamespace(**{**vars(connection(ctx)), "password": "hunter2"})

    with pytest.raises(Exception) as raised:
        postgres_utils.get_connection(literal, ctx=ctx)

    assert "hunter2" not in str(raised.value)


def test_postgres_without_a_password_connects_without_one(
    ctx: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rey_lib.db import postgres_utils

    opened: dict[str, Any] = {}
    monkeypatch.setattr(postgres_utils, "_psycopg", lambda: None)
    _no_driver(monkeypatch, opened)
    without = SimpleNamespace(**{**vars(connection(ctx)), "password": None})

    postgres_utils.get_connection(without, ctx=ctx)

    assert opened["password"] == ""


def test_mysql_resolves_the_password_as_it_opens_the_connection(
    ctx: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rey_lib.db import mysql_utils

    opened: dict[str, Any] = {}
    _no_driver(monkeypatch, opened)

    assert mysql_utils.get_connection(connection(ctx), ctx=ctx) == "connection"
    assert opened["password"] == f"value-of-{DIRECT_VAR}"
    assert connection(ctx).password == f"env.{DIRECT_DECLARATION}"


def test_sqlserver_resolves_credentials_into_the_connection_string(ctx: Any) -> None:
    from rey_lib.db import sqlserver_utils

    conn_str = sqlserver_utils._build_connection_string(connection(ctx), ctx=ctx)

    assert f"PWD={f'value-of-{DIRECT_VAR}'};" in conn_str
    assert "UID=reporting_reader;" in conn_str
    assert "env." not in conn_str
    assert connection(ctx).password == f"env.{DIRECT_DECLARATION}"


def test_ftp_resolves_user_and_password_at_login(
    ctx: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ftplib

    from rey_lib.ftp import ftp_client

    login: dict[str, Any] = {}

    class Recorder:
        def connect(self, **kwargs: Any) -> None: ...
        def login(self, **kwargs: Any) -> None:
            login.update(kwargs)
        def quit(self) -> None: ...
        def close(self) -> None: ...

    monkeypatch.setattr(ftplib, "FTP", Recorder)
    with ftp_client.ftp_session(ctx.ftp_site, ctx=ctx):
        pass

    assert login["user"] == f"value-of-{USER_VAR}"
    assert login["passwd"] == f"value-of-{NESTED_VAR}"
    assert ctx.ftp_site.user == f"env.{USER_VAR}"
    assert ctx.ftp_site.password == f"env.{NESTED_VAR}"


# -- one resolution architecture ------------------------------------------------

def _modules() -> list[tuple[str, str]]:
    """Every module of the package, as (relative path, text); hidden folders skipped."""
    found = []
    for path in sorted(PACKAGE.rglob("*.py")):
        if any(part.startswith(".") for part in path.parts):
            continue
        found.append((path.relative_to(PACKAGE.parent).as_posix(),
                      path.read_text(encoding="utf-8")))
    return found


def test_only_the_resolver_turns_a_reference_into_a_value() -> None:
    """One resolver, so a reference cannot come to mean two things.

    What is forbidden is a module that both knows secret references and reads
    the environment. Loading the declared environment file is not resolution;
    reading the env-declaration block is not resolution.
    """
    allowed = {
        "rey_lib/secrets/secret_resolver.py",   # the resolver itself
        "rey_lib/config/config_loader.py",      # loads the declared env file
        "rey_lib/config/cli.py",                # the same, before argument parsing
    }
    offenders = [
        relative for relative, text in _modules()
        if relative not in allowed
        and ("ENV_REFERENCE_PREFIX" in text or 'startswith("env.")' in text
             or "SecretReference" in text or "key_env" in text)
        and ("os.environ" in text or "os.getenv" in text)
    ]
    assert offenders == []


def test_only_the_credential_store_reaches_the_native_store() -> None:
    offenders = [relative for relative, text in _modules()
                 if "import keyring" in text or "from keyring" in text]
    assert offenders == ["rey_lib/secrets/credential_store.py"]


def test_the_removed_resolvers_are_gone() -> None:
    """No independent resolution implementation survives, under any name."""
    removed = ("resolve_env_reference", "CredentialResolver", "_EnvKeyCredential",
               "_OptionalKeyCredentialPolicy", "is_declared(")
    offenders = [(relative, name) for relative, text in _modules()
                 for name in removed if name in text]
    assert offenders == []


def test_the_reference_syntax_is_defined_once() -> None:
    """Both spellings, both phases, one constant."""
    definitions = [relative for relative, text in _modules()
                   if "ENV_REFERENCE_PREFIX = " in text]
    assert definitions == ["rey_lib/config/env_reference.py"]
