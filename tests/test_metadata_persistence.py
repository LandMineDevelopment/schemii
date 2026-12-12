from __future__ import annotations

import base64
from dataclasses import replace

import pytest
from cryptography.exceptions import InvalidTag

from schemii.common.metadata.config import MetadataConfig
from schemii.common.metadata.crypto import CredentialCipher
from schemii.common.metadata.database import (
    MetadataReadinessProbe,
    MetadataMigrationError,
    MetadataMigrator,
    packaged_migrations,
)
from schemii.common.metadata.factory import create_metadata_repositories
from schemii.common.metadata.migrations import (
    MIGRATION_PACKAGE as COMMON_MIGRATION_PACKAGE,
)
from schemii.common.metadata.secrets import read_encryption_key, read_secret_file
from schemii.schemii.metadata import (
    MIGRATION_PACKAGE as SCHEMII_MIGRATION_PACKAGE,
)
from schemii.schemer.metadata.migrations import MIGRATION_PACKAGE as SCHEMER_MIGRATION_PACKAGE
from schemii.schemoo.metadata.migrations import (
    MIGRATION_PACKAGE as SCHEMOO_MIGRATION_PACKAGE,
)


def test_metadata_storage_mode_is_explicit_and_memory_is_test_selectable() -> None:
    with pytest.raises(ValueError, match="SCHEMII_STORAGE_MODE must be explicitly set"):
        create_metadata_repositories({})

    repositories = create_metadata_repositories({"SCHEMII_STORAGE_MODE": "memory"})

    assert repositories.storage == "memory"
    assert repositories.durable is False
    from schemii.common.ai.credential_store import MemoryAiCredentialStore
    from schemii.common.ai.instance_provider_store import MemoryInstanceAiProviderStore

    assert isinstance(repositories.ai_credentials, MemoryAiCredentialStore)
    assert isinstance(repositories.ai_instance_providers, MemoryInstanceAiProviderStore)
    repositories.check_readiness()

    with pytest.raises(ValueError, match="must not be set"):
        create_metadata_repositories(
            {
                "SCHEMII_STORAGE_MODE": "memory",
                "SCHEMII_METADATA_DSN": "host=metadata dbname=schemii",
            }
        )

    with pytest.raises(ValueError, match="SCHEMII_METADATA_DSN is required"):
        create_metadata_repositories({"SCHEMII_STORAGE_MODE": "postgresql"})


def test_metadata_configuration_requires_absolute_secret_files() -> None:
    with pytest.raises(ValueError, match="password file must be an absolute path"):
        MetadataConfig(
            dsn="host=metadata dbname=schemii",
            password_file="password",
            encryption_key_file="/run/secrets/key",
        )

    with pytest.raises(ValueError, match="encryption key file must be an absolute path"):
        MetadataConfig(
            dsn="host=metadata dbname=schemii",
            password_file="/run/secrets/password",
            encryption_key_file="key",
        )


def test_postgres_factory_composes_encrypted_ai_credentials(monkeypatch, tmp_path) -> None:
    import schemii.common.metadata.factory as factory_module
    from schemii.common.ai.credential_store import PostgresAiCredentialStore
    from schemii.common.ai.instance_provider_store import PostgresInstanceAiProviderStore

    key_file = tmp_path / "key"
    key_file.write_text(base64.b64encode(bytes(range(32))).decode("ascii") + "\n")
    monkeypatch.setattr(factory_module.MetadataMigrator, "migrate", lambda self: 22)
    repositories = create_metadata_repositories(
        {
            "SCHEMII_STORAGE_MODE": "postgresql",
            "SCHEMII_METADATA_DSN": "host=metadata dbname=schemii",
            "SCHEMII_METADATA_PASSWORD_FILE": str(tmp_path / "password"),
            "SCHEMII_METADATA_ENCRYPTION_KEY_FILE": str(key_file),
        },
        migration_packages=(
            COMMON_MIGRATION_PACKAGE,
            SCHEMII_MIGRATION_PACKAGE,
            SCHEMOO_MIGRATION_PACKAGE,
            SCHEMER_MIGRATION_PACKAGE,
        ),
    )

    store = repositories.ai_credentials
    assert isinstance(store, PostgresAiCredentialStore)
    assert isinstance(repositories.ai_instance_providers, PostgresInstanceAiProviderStore)
    assert repositories.ai_instance_providers._connection_factory is repositories.connection_factory
    assert store._connection_factory is repositories.connection_factory
    encrypted = store._encrypt("owner", "primary", "openai", {"apiKey": "secret"})
    assert CredentialCipher(bytes(range(32))).decrypt(
        "owner", "ai-credential:primary", encrypted
    ) == '{"provider_id":"openai","credential":{"apiKey":"secret"}}'


def test_secret_files_are_strict_and_encryption_keys_are_exact(tmp_path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("database-password\n", encoding="utf-8")
    assert read_secret_file(str(secret), "TEST_SECRET") == "database-password"

    secret.write_text(" database-password\n", encoding="utf-8")
    with pytest.raises(ValueError, match="exactly one non-empty line"):
        read_secret_file(str(secret), "TEST_SECRET")

    key_file = tmp_path / "key"
    key = bytes(range(32))
    key_file.write_text(base64.b64encode(key).decode("ascii") + "\n", encoding="utf-8")
    assert read_encryption_key(str(key_file)) == key

    key_file.write_text(base64.b64encode(key[:-1]).decode("ascii") + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="256-bit"):
        read_encryption_key(str(key_file))


def test_credentials_are_authenticated_to_owner_and_connection() -> None:
    cipher = CredentialCipher(bytes(range(32)))
    encrypted = cipher.encrypt("owner-a", "pg_" + "a" * 32, "private password")

    assert cipher.decrypt("owner-a", "pg_" + "a" * 32, encrypted) == "private password"
    assert b"private password" not in encrypted.ciphertext
    with pytest.raises(InvalidTag):
        cipher.decrypt("owner-b", "pg_" + "a" * 32, encrypted)
    with pytest.raises(InvalidTag):
        cipher.decrypt("owner-a", "pg_" + "b" * 32, encrypted)


def test_metadata_readiness_probe_executes_and_closes_or_wraps_failure() -> None:
    class Cursor:
        def __init__(self, row):
            self.row = row
            self.executed = []

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, query):
            self.executed.append(query)

        def fetchone(self):
            return self.row

    class Connection:
        def __init__(self, row):
            self.cursor_instance = Cursor(row)
            self.closed = False

        def cursor(self):
            return self.cursor_instance

        def close(self):
            self.closed = True

    connection = Connection({"ready": 1})
    MetadataReadinessProbe(lambda: connection)()

    assert connection.cursor_instance.executed == ["SELECT 1 AS ready"]
    assert connection.closed is True

    broken = Connection(None)
    with pytest.raises(RuntimeError, match="Durable metadata is temporarily unavailable"):
        MetadataReadinessProbe(lambda: broken)()
    assert broken.closed is True


def test_common_metadata_migrations_are_product_independent() -> None:
    migrations = packaged_migrations((COMMON_MIGRATION_PACKAGE,))

    assert [migration.version for migration in migrations] == [1]
    assert migrations[0].name == "0001_connections.sql"
    assert "CREATE TABLE metadata.postgres_connections" in migrations[0].sql
    assert "CREATE SCHEMA IF NOT EXISTS schemii" not in migrations[0].sql


def test_composed_metadata_history_preserves_deployed_names_and_checksums() -> None:
    migrations = packaged_migrations(
        (
            COMMON_MIGRATION_PACKAGE,
            SCHEMII_MIGRATION_PACKAGE,
            SCHEMOO_MIGRATION_PACKAGE,
            SCHEMER_MIGRATION_PACKAGE,
        )
    )

    assert [migration.version for migration in migrations] == [
        1,
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
        13,
        14,
        15,
        16,
        17,
        18,
        19,
        20,
        21,
        22,
        23,
        24,
        25,
        26,
        27,
        28,
        29,
        30,
        31,
        32,
        33,
        34,
        35,
        36,
        37,
        38,
        39,
        40,
        41,
        42,
        43,
        44,
        45,
        46,
        47,
    ]
    assert {migration.name: migration.checksum for migration in migrations} == {
        "0001_connections.sql": "c00ad440b1237618dab9515c9113bcde5ef63721d642f0764e6eb9ae1bdadc65",
        "0002_schemii_workspaces.sql": "06e20fb4ff4624a7246616307dc1d81db53ca2bffe8f9a261b53b097d1725c91",
        "0003_schemii_designs.sql": "2a92c8fceaf2c1edd7793f4205b5fc65f7c283bdae6ec778af1f9845dc20650e",
        "0004_workspace_column_display_orders.sql": "b796f89804fb1144d9f3d1ff71040117dd15aa6be2d6e77db6c169758985063c",
        "0005_workspace_design_imports.sql": "2914f5484fcac5d1a0bca4aa33b61cadb130149882704d5aea05d6738c00c28b",
        "0006_schemii_migrations.sql": "d41dab9b6db1bf1b7e859e241c89200825594d8c92022157375f5faf34dc5d91",
        "0007_design_history.sql": "f5bd7323f69fe20a17eedbe988079845dab36c77533b5424f4dbad3ea1200635",
        "0008_migration_execution_leases.sql": "3e88e8793cce822a50a563df389b0d97416dc8b8ec4ebf8062f3309f2fcebf9c",
        "0009_async_migration_execution.sql": "d752bbef98a6d639f90d9a25c6423c41aea28801d3e4a1c12c86fcff9f706adc",
        "0010_metadata_retention_indexes.sql": "2f5a939e2a0f2f199db11f81a330908551d07c926019983a686b7defea76af52",
        "0011_console_executions.sql": "6f98a2f29b676f3bfb1e69a6d3c3d5e507bdf30a2f885a3ae769c982ca5c939c",
        "0012_remove_workspace_modes.sql": "e8c7428bfa7e3143bbfe49df044520c06ddaba4926b9df2a51c9be4879876bcf",
        "0013_unique_workspace_targets.sql": "06c8c323f5f25c3a7f34edcdd636c5d08b975d006238065b60a698d2b2323a4e",
        "0014_console_transactions.sql": "5ebae3eb1abe811be761ee02458827d83095af5f8a147df60afc5beb95e402cf",
        "0015_console_saved_queries.sql": "472a6c067bc7e10c96ade52915d9e93023f6de69ac9ce7d2fc431e9fe209d431",
        "0016_console_query_starters.sql": "03725dd0b2e4a95b0ecb0fb452af9dd705a11d3b0bab9fe84a86ee2e3439e76b",
        "0017_console_result_privacy_and_history.sql": "2c4416a083f9058fc33bced8b03a8392ee96fcc5b06e3980233041f68b9eb8fd",
            "0018_limit_events.sql": "61d9a1522051aac24226a3ceeb57d69ba9859ecf53806fa57068399739d73412",
            "0019_ai_assistant.sql": "0f4a8baf1a85aee4e7e4f9d65227134a9347add2776f982553ff28367789fece",
            "0020_ai_lifecycle_retention.sql": "e341b3a48847351054e03835454fda22d6f1c7bbc16c06017b375cc082c74b94",
            "0021_ai_credentials.sql": "c5378cf82fb32ede10d44481e940474ddc84ae4eb1e5fed8af87dce141e07bbf",
            "0022_ai_credential_activity.sql": "eb6bfa354d91d2307ed26349be47c03e1611af0abf709270c9b7710d6f809758",
        "0023_console_preferences.sql": "b7ecb231f3ca4c6dcd017e537ca6b9882db32bf737723bc72617941be5ac37a4",
        "0024_ai_read_continuations.sql": "8cf84f7fd08300e0ecd1ad778ca4fa4d0f57a81d449d5cb8fe6d725396e50621",
        "0025_ai_action_policies.sql": "0f9e6a0df3a76a4ecc1c64fc846ebc3328d4ba336683d6680246dd0c45e2492f",
        "0026_ai_migration_recovery.sql": "a4b6db530ce706ceb9f4b3015951487bb96eed582a9f4e0bafc799894b2f3e39",
        "0027_schemoo_models.sql": "580b4e31d851132934a2c785db81d0a888b27dbdda9790ed2cc8f945222a124b",
        "0028_explicit_model_exposure.sql": "cd5d61feae9fcb9f58593369d1e16a7ea2a022296256c30220c4365deb6a8c9f",
        "0029_unknown_ai_read_counts.sql": "25242c625e8bb12f8f4eca8d1aefebf6af94b0afd4cfca1e80377f40b97fd779",
        "0030_product_ai_conversations.sql": "59583b8179e9162855fc4128147334de9520d71949b2aa615697cfe623d6007f",
        "0031_saved_model_previews.sql": "54efa0f765ee57d70eea7ae20f51a9f61cccafb942e283e9392d59315ae5fad5",
        "0032_bulk_jobs.sql": "60240b99fd85c7073863157105206e2377c24b0d6546bbb890d05afea49d92f2",
        "0033_ai_reasoning_effort.sql": "867493b096db1afea53f650f683a1277480e9b6268be7e34b98168d3dc7f146d",
        "0035_schemer_dashboards.sql": "491218070718c6e1f9b71d7af18d5b67b7ee2c972b91191cb5188b62638945e8",
        "0036_optional_dashboard_filters.sql": "4ac962febf95b1b3f1bc48a8c40fc27ecb95b0127837fdd6e442088a7c2085ec",
        "0037_accounts_roles.sql": "25f5b50adb361727a65f595be3fe680a7d930eff2f1c7e8c0476fd1972e46917",
        "0038_report_execution_identity.sql": "f36f89d5c959a1e37cb52da1312adc1303806d76534466838c52f53b7e58137f",
        "0039_product_access_roles.sql": "1f306b654fefc5e315543ad0d500713903fa6e2d810b9e28be515a794bd763ae",
        "0040_managed_model_sources.sql": "94cbe715704ed81c5201d61f493ae3450c5a7466eb422f224c3e5380477dd4b9",
        "0041_managed_schemii_targets.sql": "d06b6707a1e591b5a1785abbe02f008904ddd0bed94d0280166d822d5c6dacd7",
        "0042_schemii_connection_ownership.sql": "21684a726de90bb8b5cafbcaf111dbfd5e0edc353d2a60ad538b7c3452c0aa62",
        "0043_ai_zen_credentials.sql": "4178342000f173ca17e8054fb0a63cdab576da41a07ff5f77cecf90859159e95",
        "0044_ai_shared_codex.sql": "ee350801467bb5fbf250010d5291da6ca1b814e2b0d72b2ca1edb06ee87e8b4a",
        "0045_ai_instance_role_grants.sql": "75040d3a40204826854676e4805a73d556cd637a9888476dcbe71f51bbbdcaa0",
        "0046_console_report_origin.sql": "195a4c2a5af4b5eb1fc0a5c45070964a787368b72e8a9098e4c5439afda5c5c5",
        "0047_workspace_import_safety.sql": "0f164c4990be15053bfd6b55509a4403a963a0e8e25222470bd5ff07b0a98349",
        "0034_ai_console_app_actions.sql": "507abfedba95dbfcede1f994af7823a7b596edd9a2973cbfd4927c50cbd0eff0",
    }
    assert migrations[1].name == "0002_schemii_workspaces.sql"
    assert "CREATE TABLE schemii.workspaces" in migrations[1].sql
    assert "CREATE TABLE schemii.workspace_targets" in migrations[1].sql
    assert "CREATE TABLE schemii.workspace_table_positions" in migrations[1].sql
    assert "ON DELETE RESTRICT" in migrations[1].sql
    privacy_migration = next(
        migration.sql
        for migration in migrations
        if migration.name == "0017_console_result_privacy_and_history.sql"
    )
    assert "DROP COLUMN IF EXISTS rows_document" in privacy_migration
    assert "CREATE TABLE schemii.console_query_history" in privacy_migration
    assert "error_message" not in privacy_migration
    limit_events_migration = next(
        migration.sql
        for migration in migrations
        if migration.name == "0018_limit_events.sql"
    )
    assert "CREATE TABLE metadata.limit_events" in limit_events_migration
    assert "query_text" not in limit_events_migration
    assert "row_data" not in limit_events_migration
    assert migrations[2].name == "0003_schemii_designs.sql"
    assert "CREATE TABLE schemii.workspace_designs" in migrations[2].sql
    assert "CREATE TABLE schemii.workspace_design_layouts" in migrations[2].sql
    assert "camera and inspector state remain browser-owned" in migrations[2].sql
    assert migrations[3].name == "0004_workspace_column_display_orders.sql"
    assert "CREATE TABLE schemii.workspace_table_column_orders" in migrations[3].sql
    assert "PostgreSQL attnum remains authoritative" in migrations[3].sql
    assert "CREATE TABLE schemii.workspace_design_history_entries" in migrations[6].sql
    assert "CREATE TABLE schemii.workspace_design_position_memory" in migrations[6].sql
    assert migrations[7].name == "0008_migration_execution_leases.sql"
    assert "lease_expires_at" in migrations[7].sql
    assert migrations[8].name == "0009_async_migration_execution.sql"
    assert "durable queued work" in migrations[8].sql
    assert migrations[9].name == "0010_metadata_retention_indexes.sql"
    assert "migration_plans_retention_idx" in migrations[9].sql
    assert "workspace_design_history_transitions_retention_idx" in migrations[9].sql
    assert migrations[10].name == "0011_console_executions.sql"
    assert "UNIQUE (owner_id, connection_id, database_name, namespace)" in migrations[12].sql
    assert "CREATE TABLE schemii.console_executions" in migrations[10].sql
    assert "CREATE TABLE schemii.console_saved_queries" in migrations[14].sql
    assert "ADD COLUMN starter" in migrations[15].sql


def test_metadata_migration_accepts_only_matching_deployed_prefixes() -> None:
    migrations = packaged_migrations((
        COMMON_MIGRATION_PACKAGE, SCHEMII_MIGRATION_PACKAGE,
        SCHEMOO_MIGRATION_PACKAGE, SCHEMER_MIGRATION_PACKAGE,
    ))
    migrator = MetadataMigrator(lambda: None, migrations)
    rows = [
        {"version": item.version, "name": item.name, "checksum": item.checksum}
        for item in migrations
    ]
    safety_first = dict(rows[46], version=46, name="0046_workspace_import_safety.sql")
    report_last = dict(rows[45], version=47, name="0047_console_report_origin.sql")
    alternate = [*rows[:45], safety_first, report_last, *rows[47:]]
    assert migrator._pending_migrations(alternate[:46]) == (
        replace(migrations[45], version=47, name=report_last["name"]),
        *migrations[47:],
    )
    assert migrator._pending_migrations(alternate) == ()
    # A reused migrator must still select the normal order for another database.
    assert migrator._pending_migrations([]) == migrations
    assert migrator._pending_migrations(rows[:45]) == migrations[45:]
    assert migrator._pending_migrations(rows[:46]) == migrations[46:]
    assert migrator._pending_migrations(rows) == ()

    for invalid in (
        [dict(rows[0], checksum="0" * 64), *alternate[1:]],
        [*rows[:45], dict(rows[45], checksum=safety_first["checksum"])],
        [*rows[:45], dict(safety_first, checksum=rows[45]["checksum"])],
        [*rows[:45], dict(safety_first, name="0046_unknown.sql")],
        [*rows[:46], report_last],
        [*alternate[:46], rows[46]],
        [*alternate[:46], dict(report_last, checksum="0" * 64)],
        [*rows[:45], rows[46]],
        [*alternate, dict(report_last, version=len(rows) + 1)],
    ):
        with pytest.raises(MetadataMigrationError):
            migrator._pending_migrations(invalid)


def test_migration_composition_rejects_duplicate_and_gapped_versions() -> None:
    common = packaged_migrations((COMMON_MIGRATION_PACKAGE,))

    with pytest.raises(MetadataMigrationError, match="must not be empty"):
        packaged_migrations(())
    with pytest.raises(MetadataMigrationError, match="registered twice"):
        packaged_migrations((COMMON_MIGRATION_PACKAGE, COMMON_MIGRATION_PACKAGE))
    with pytest.raises(MetadataMigrationError, match="contiguous history"):
        packaged_migrations((SCHEMII_MIGRATION_PACKAGE,))
    with pytest.raises(MetadataMigrationError, match="versions must be unique"):
        MetadataMigrator(lambda: None, (common[0], common[0]))


def test_durable_ai_operation_constraint_matches_application_kinds():
    import re
    from typing import get_args
    from importlib.resources import files
    from schemii.schemii.ai.models import SchemiiAiOperation
    from schemii.schemii.metadata import MIGRATION_PACKAGE
    revisions = sorted((file for file in files(MIGRATION_PACKAGE).iterdir() if file.name.endswith('.sql')), key=lambda file: file.name)
    constraints = [file.read_text() for file in revisions if 'ADD CONSTRAINT ai_operations_kind_check' in file.read_text()]
    allowed = set(re.findall(r"'([a-z_]+)'", constraints[-1]))
    assert allowed == set(get_args(SchemiiAiOperation.model_fields['kind'].annotation))
