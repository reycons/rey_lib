"""Encryption keys are secrets, resolved through the shared contract (#1532).

An encrypt transform declares its key with ``key_env`` -- the existing governed
declaration, unchanged. ``build_secrets`` resolves it through ``SecretResolver``.
The former fallback, which used the variable's NAME as the key when the variable
was unset, is gone: an unset key is a controlled failure.
"""

from __future__ import annotations

from typing import Any

import pytest

from rey_lib.errors.error_utils import ConfigError
from rey_lib.files.file_loader import build_secrets

VARIABLE = "REY_TEST_ACCOUNT_ENCRYPTION_KEY"
KEY = "synthetic-fernet-key-for-tests"


def _declaration(**transform: Any) -> dict[str, Any]:
    """A transform declaration with one encrypt column and one plain column."""
    return {"columns": [
        {"name": "account_number", "transform": {"type": "encrypt", **transform}},
        {"name": "account_name", "source": "Account name"},
    ]}


def test_the_existing_key_env_declaration_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(VARIABLE, KEY)

    assert build_secrets(_declaration(key_env=VARIABLE)) == {VARIABLE: KEY}


def test_an_unset_key_fails_and_the_name_is_never_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(VARIABLE, raising=False)

    with pytest.raises(ConfigError, match="account_number") as raised:
        build_secrets(_declaration(key_env=VARIABLE))

    assert VARIABLE in str(raised.value)


def test_an_empty_key_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(VARIABLE, "")

    with pytest.raises(ConfigError, match="is not set"):
        build_secrets(_declaration(key_env=VARIABLE))


def test_the_failure_carries_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(VARIABLE, KEY)
    declaration = _declaration(key_env=VARIABLE)
    declaration["columns"].append(
        {"name": "other", "transform": {"type": "encrypt", "key_env": "REY_TEST_UNSET_KEY"}})
    monkeypatch.delenv("REY_TEST_UNSET_KEY", raising=False)

    with pytest.raises(ConfigError) as raised:
        build_secrets(declaration)

    assert KEY not in str(raised.value)


def test_no_encrypt_transform_resolves_nothing() -> None:
    assert build_secrets({"columns": [{"name": "a", "source": "A"}]}) == {}


def test_a_key_shared_by_two_columns_is_resolved_once_into_one_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(VARIABLE, KEY)
    declaration = _declaration(key_env=VARIABLE)
    declaration["columns"].append(
        {"name": "again", "transform": {"type": "encrypt", "key_env": VARIABLE}})

    assert build_secrets(declaration) == {VARIABLE: KEY}
