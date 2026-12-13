"""Real PostgreSQL checks for the installation-owned Zen credential and grants."""

from uuid import uuid4

import pytest
from pydantic import SecretStr

from schemii.common.ai.authorization import read_instance_grants
from schemii.common.auth.routes import AccountCreate
from schemii.common.auth.service import AuthService
from schemii.common.connections.models import PostgresConnectionCreate


def test_instance_zen_key_is_encrypted_and_grants_are_exact(postgres_metadata):
    store = postgres_metadata.repositories.ai_instance_providers
    if store.status()["connected"]:
        pytest.skip("Refusing to replace an existing installation Zen key")
    factory = postgres_metadata.connection_factory
    auth = AuthService(factory, enabled=True, setup_token="integration-only-not-used")
    username = "it_zen_" + uuid4().hex
    user = auth.create_user(AccountCreate(
        username=username, display_name="Zen integration user", password="integration-password-123"))
    user_id = user["id"]
    profile = None
    try:
        profile = postgres_metadata.repositories.connections.create(user_id, PostgresConnectionCreate(
            name="Zen integration database", host="integration-postgres", port=5432,
            database="integration_data", username="integration_reader",
            password=SecretStr("fixture-only-password"),
        ))
        assert store.resolve(user_id, "schemii") is None
        assert store.set_key("fake-zen-integration")["connected"]
        store.upsert_grant(user_id, "schemii", user_id, profile.id)
        assert store.resolve(user_id, "schemii") is None
        assert store.resolve(user_id, "schemoo", user_id, profile.id) is None
        assert store.resolve(user_id, "schemii", user_id, profile.id)["credential"] == "fake-zen-integration"
        with factory() as connection:
            row = connection.execute("SELECT ciphertext FROM metadata.ai_instance_provider_credentials "
                                     "WHERE provider_id='opencode'").fetchone()
            assert b"fake-zen-integration" not in bytes(row["ciphertext"])
        old_generation = store.generation()
        store.set_key("replacement-zen-integration")
        assert store.generation() > old_generation
        assert store.resolve(user_id, "schemii", user_id, profile.id)["credential"] == "replacement-zen-integration"
        assert store.delete_grant(user_id, "schemii", user_id, profile.id)
        assert store.resolve(user_id, "schemii", user_id, profile.id) is None
    finally:
        store.clear_key()
        with factory() as connection:
            if profile is not None:
                connection.execute("DELETE FROM metadata.postgres_connections WHERE owner_id=%s AND id=%s",
                                   (user_id, profile.id))
            connection.execute("DELETE FROM metadata.auth_accounts WHERE user_id=%s", (user_id,))
            connection.execute("DELETE FROM metadata.users WHERE id=%s", (user_id,))


def test_instance_codex_credential_policy_and_revision_are_durable(postgres_metadata):
    store = postgres_metadata.repositories.ai_instance_providers
    if store.status("openai-codex")["connected"]:
        pytest.skip("Refusing to replace an existing installation Codex credential")
    factory = postgres_metadata.connection_factory
    auth = AuthService(factory, enabled=True, setup_token="integration-only-not-used")
    user = auth.create_user(AccountCreate(
        username="it_codex_" + uuid4().hex, display_name="Codex integration user",
        password="integration-password-123"))
    user_id = user["id"]
    role_id = "role_it_ai_" + uuid4().hex
    credential = {"type": "oauth", "refresh": "fixture-refresh-secret"}
    try:
        assert store.set_credential("openai-codex", credential)["connected"]
        assert store.credential() == {"credential": credential,
                                      "generation": store.generation("openai-codex")}
        with factory() as connection:
            row = connection.execute("SELECT ciphertext FROM metadata.ai_instance_provider_credentials "
                                     "WHERE provider_id='openai-codex'").fetchone()
            assert b"fixture-refresh-secret" not in bytes(row["ciphertext"])

        first = store.upsert_grant(user_id, "schemii", provider_id="openai-codex")
        assert first["modelId"] == "gpt-6-luna"
        assert first["reasoningEffort"] == "default"
        assert store.list_grants("openai-codex") == [first]
        assert store.get_grant(user_id, "schemii", provider_id="openai-codex") == first
        assert store.resolve(user_id, "schemii") is None
        assert store.resolve(user_id, "schemii", provider_id="openai-codex")["credential"] == credential

        second = store.add_grant(user_id, "schemii", model_id="gpt-6-sol",
                                 reasoning_effort="high")
        assert len(store.list_grants("openai-codex")) == 2
        assert store.delete_model_grant(user_id, "schemii", model_id="gpt-6-sol",
                                        reasoning_effort="high")
        assert store.list_grants("openai-codex") == [first]
        assert second["revision"] > first["revision"]
        with factory() as connection:
            connection.execute("INSERT INTO metadata.auth_roles (id, name, capabilities) VALUES (%s, %s, %s)",
                               (role_id, role_id, '["schemii:access"]'))
            connection.execute("INSERT INTO metadata.auth_user_roles (user_id, role_id) VALUES (%s, %s)",
                               (user_id, role_id))
        role_grant = store.upsert_role_grant(role_id, "schemii", provider_id="openai-codex",
                                             model_id="gpt-6-sol", reasoning_effort="high")
        assert store.list_role_grants("openai-codex") == [role_grant]

        def grants(actor=user_id, scope=("schemii", None, None), generation=None):
            return read_instance_grants(store, auth, actor, ["openai-codex"], scope, generation=generation)

        assert grants(generation=store.generation("openai-codex")) == {"openai-codex": [
            {**first, "source": "user"}, {**role_grant, "source": "role"}]}
        assert not grants(generation=0)
        assert not grants(actor=postgres_metadata.owner_id)
        assert not grants(scope=("schemii", user_id, "pg_" + "1" * 32))
        with factory() as connection:
            connection.execute("UPDATE metadata.auth_accounts SET disabled = true WHERE user_id = %s", (user_id,))
        assert not grants()
        assert store.delete_role_grant(role_id, "schemii", provider_id="openai-codex",
                                       model_id="gpt-6-sol", reasoning_effort="high")

        refreshed = {"type": "oauth", "refresh": "fixture-rotated-secret"}
        generation = store.generation("openai-codex")
        assert store.save_credential("openai-codex", refreshed, generation)
        assert store.generation("openai-codex") == generation
        changed = store.upsert_grant(user_id, "schemii", provider_id="openai-codex",
                                     model_id="gpt-6-sol", reasoning_effort="high")
        assert changed["revision"] > first["revision"]
        assert changed["modelId"] == "gpt-6-sol"
        assert store.delete_grant(user_id, "schemii", provider_id="openai-codex")
        assert store.resolve(user_id, "schemii", provider_id="openai-codex") is None
        recreated = store.upsert_grant(user_id, "schemii", provider_id="openai-codex")
        assert recreated["revision"] > changed["revision"]
        assert store.clear_credential("openai-codex")["generation"] > generation
        assert not store.save_credential("openai-codex", credential, generation)
        assert store.credential() is None
    finally:
        store.clear_credential("openai-codex")
        with factory() as connection:
            connection.execute("DELETE FROM metadata.auth_roles WHERE id=%s", (role_id,))
            connection.execute("DELETE FROM metadata.auth_accounts WHERE user_id=%s", (user_id,))
            connection.execute("DELETE FROM metadata.users WHERE id=%s", (user_id,))
