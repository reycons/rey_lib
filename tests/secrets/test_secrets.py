"""The shared secret objects (#1532): reference, credential store, resolver.

The credential store is answered by in-memory keyring backends that behave as
each case needs, through ``CredentialStore``'s ``backend`` argument. No test
reaches the machine's own keychain, and no secret value appears in any
assertion message.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from keyring.backend import KeyringBackend
from keyring.backends import fail
from keyring.errors import KeyringError, PasswordDeleteError

from rey_lib.errors.error_utils import ConfigError
from rey_lib.secrets import CredentialStore, SecretReference, SecretResolver

SECRET = "synthetic-credential-value"


class MemoryBackend(KeyringBackend):
    """A secure, working native store, in memory."""

    priority = 5  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self.held: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.held.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.held[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.held:
            raise PasswordDeleteError("not found")
        del self.held[(service, username)]


class PlaintextLikeBackend(MemoryBackend):
    """Works, but declares itself below a secure native store (as plaintext stores do)."""

    priority = 0.5  # type: ignore[assignment]


class CorruptingBackend(MemoryBackend):
    """Declares itself secure, but does not give back what was stored."""

    def get_password(self, service: str, username: str) -> str | None:
        value = super().get_password(service, username)
        return None if value is None else value[::-1]


class RefusingDeleteBackend(MemoryBackend):
    """Refuses to delete what it holds, after the store is verified."""

    refuse = False

    def delete_password(self, service: str, username: str) -> None:
        if self.refuse:
            raise PasswordDeleteError("refused")
        super().delete_password(service, username)


class BrokenBackend(MemoryBackend):
    """Fails every operation once the store is verified."""

    broken = False

    def get_password(self, service: str, username: str) -> str | None:
        if self.broken:
            raise KeyringError("unavailable")
        return super().get_password(service, username)


# -- SecretReference -------------------------------------------------------------


class TestSecretReference:
    def test_the_mapping_form_for_each_source(self) -> None:
        env = SecretReference.from_declaration({"source": "env", "name": "N"}, owner="o")
        store = SecretReference.from_declaration(
            SimpleNamespace(source="credential_store", service="rey-auth", account="rey_bff"),
            owner="o")

        assert (env.source, env.name) == ("env", "N")
        assert (store.source, store.service, store.account) == (
            "credential_store", "rey-auth", "rey_bff")

    def test_the_estates_string_form_is_the_env_source(self) -> None:
        assert SecretReference.from_declaration("env.N", owner="o") == SecretReference(
            source="env", name="N", owner="o")

    @pytest.mark.parametrize("declaration", [
        SECRET, {"source": "keychain", "service": "s", "account": "a"},
        {"source": "credential_store", "service": "s"}, {"source": "env"}, None,
    ], ids=["literal", "unknown-source", "no-account", "no-name", "none"])
    def test_a_bad_declaration_is_refused(self, declaration: Any) -> None:
        with pytest.raises(ConfigError) as raised:
            SecretReference.from_declaration(declaration, owner="client x")

        assert "client x" in str(raised.value)
        assert SECRET not in str(raised.value)

    def test_identity_is_source_locator_and_owner(self) -> None:
        one = SecretReference(source="credential_store", service="s", account="a", owner="o")

        assert one == SecretReference(source="credential_store", service="s", account="a",
                                      owner="o")
        assert one != SecretReference(source="credential_store", service="s", account="a",
                                      owner="other")
        assert len({one, SecretReference(source="credential_store", service="s",
                                         account="a", owner="o")}) == 1

    def test_it_holds_no_value_and_has_no_resolve(self) -> None:
        reference = SecretReference(source="env", name="N", owner="o")

        assert not hasattr(reference, "resolve")
        assert not hasattr(reference, "__dict__")
        assert repr(reference) == "<SecretReference env:N owner='o'>"


# -- CredentialStore -------------------------------------------------------------


class TestCredentialStore:
    def test_set_get_exists_delete(self) -> None:
        store = CredentialStore(MemoryBackend())

        store.set("rey-auth", "rey_bff", SECRET)

        assert store.get("rey-auth", "rey_bff") == SECRET
        assert store.exists("rey-auth", "rey_bff") is True
        assert store.delete("rey-auth", "rey_bff") is True
        assert store.exists("rey-auth", "rey_bff") is False

    def test_deleting_a_missing_entry_is_reported_as_missing(self) -> None:
        assert CredentialStore(MemoryBackend()).delete("rey-auth", "absent") is False

    def test_a_refused_deletion_is_a_failure_not_a_success(self) -> None:
        backend = RefusingDeleteBackend()
        store = CredentialStore(backend)
        store.set("rey-auth", "rey_bff", SECRET)
        backend.refuse = True

        with pytest.raises(ConfigError, match="still held"):
            store.delete("rey-auth", "rey_bff")

    def test_exists_answers_only_a_boolean(self) -> None:
        store = CredentialStore(MemoryBackend())
        store.set("rey-auth", "rey_bff", SECRET)

        assert store.exists("rey-auth", "rey_bff") is True

    def test_a_missing_credential_is_a_controlled_failure(self) -> None:
        with pytest.raises(ConfigError, match="holds no credential for rey-auth/absent"):
            CredentialStore(MemoryBackend()).get("rey-auth", "absent")

    @pytest.mark.parametrize("backend", [fail.Keyring(), PlaintextLikeBackend()],
                             ids=["keyring-fail", "plaintext-like"])
    def test_an_insecure_or_unavailable_store_is_refused(self, backend: Any) -> None:
        with pytest.raises(ConfigError, match="No secure native credential store"):
            CredentialStore(backend).get("rey-auth", "rey_bff")

    def test_a_store_that_misbehaves_is_refused_by_behaviour(self) -> None:
        with pytest.raises(ConfigError, match="behaviour check"):
            CredentialStore(CorruptingBackend()).exists("rey-auth", "rey_bff")

    def test_the_probe_leaves_nothing_behind(self) -> None:
        backend = MemoryBackend()

        CredentialStore(backend).exists("rey-auth", "rey_bff")

        assert backend.held == {}

    def test_a_backend_error_names_no_value(self) -> None:
        backend = BrokenBackend()
        store = CredentialStore(backend)
        store.set("rey-auth", "rey_bff", SECRET)
        backend.broken = True

        with pytest.raises(ConfigError) as raised:
            store.get("rey-auth", "rey_bff")

        assert SECRET not in str(raised.value)
        assert "rey-auth/rey_bff" in str(raised.value)

    def test_an_empty_credential_is_not_stored(self) -> None:
        with pytest.raises(ConfigError, match="empty"):
            CredentialStore(MemoryBackend()).set("rey-auth", "rey_bff", "")

    def test_its_repr_names_the_backend_only(self) -> None:
        store = CredentialStore(MemoryBackend())
        store.set("rey-auth", "rey_bff", SECRET)

        assert SECRET not in repr(store)
        assert "MemoryBackend" in repr(store)


# -- SecretResolver --------------------------------------------------------------


class TestSecretResolver:
    def test_an_env_reference_is_read_now(self, monkeypatch: pytest.MonkeyPatch) -> None:
        resolver = SecretResolver({"N": "REY_TEST_SECRET"})
        reference = SecretReference(source="env", name="N", owner="o")
        monkeypatch.setenv("REY_TEST_SECRET", SECRET)

        assert resolver.resolve(reference) == SECRET
        monkeypatch.setenv("REY_TEST_SECRET", "rotated")
        assert resolver.resolve(reference) == "rotated"

    def test_a_store_reference_is_read_from_the_store(self) -> None:
        store = CredentialStore(MemoryBackend())
        store.set("rey-auth", "rey_bff", SECRET)
        reference = SecretReference(source="credential_store", service="rey-auth",
                                    account="rey_bff", owner="o")

        assert SecretResolver(store=store).resolve(reference) == SECRET

    def test_a_missing_store_credential_does_not_fall_back_to_the_environment(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("REY_TEST_SECRET", SECRET)
        resolver = SecretResolver({"rey_bff": "REY_TEST_SECRET"},
                                  store=CredentialStore(MemoryBackend()))
        reference = SecretReference(source="credential_store", service="rey-auth",
                                    account="rey_bff", owner="client x")

        with pytest.raises(ConfigError, match="client x") as raised:
            resolver.resolve(reference)

        assert SECRET not in str(raised.value)

    def test_an_unset_env_variable_does_not_fall_back_to_the_store(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("REY_TEST_SECRET", raising=False)
        store = CredentialStore(MemoryBackend())
        store.set("rey-auth", "N", SECRET)

        with pytest.raises(ConfigError, match="is not set"):
            SecretResolver({"N": "REY_TEST_SECRET"}, store=store).resolve(
                SecretReference(source="env", name="N", owner="o"))

    def test_an_undeclared_env_reference_is_refused(self) -> None:
        resolver = SecretResolver({})
        reference = SecretReference(source="env", name="N", owner="client x")

        assert resolver.declares(reference) is False
        with pytest.raises(ConfigError, match="not declared"):
            resolver.require_declared(reference)
        with pytest.raises(ConfigError, match="not declared"):
            resolver.resolve(reference)

    def test_an_env_only_resolver_never_touches_a_credential_store(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("REY_TEST_SECRET", SECRET)
        resolver = SecretResolver({"N": "REY_TEST_SECRET"},
                                  store=CredentialStore(fail.Keyring()))

        assert resolver.resolve(SecretReference(source="env", name="N", owner="o")) == SECRET

    def test_for_context_reads_the_env_block_and_keeps_no_context(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ctx = SimpleNamespace(env=[SimpleNamespace(name="N", env_var="REY_TEST_SECRET")])
        monkeypatch.setenv("REY_TEST_SECRET", SECRET)

        resolver = SecretResolver.for_context(ctx)

        assert resolver.resolve(SecretReference(source="env", name="N", owner="o")) == SECRET
        assert not any(value is ctx for value in (getattr(resolver, slot)
                                                  for slot in SecretResolver.__slots__))
        assert SECRET not in repr(resolver)
