"""Upgrade populated, independently owned databases with both deployed ledgers."""

from dataclasses import replace
import os
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import psycopg
from psycopg import sql
from psycopg.rows import dict_row
import pytest

from schemii.common.auth.service import AuthService
from schemii.common.connections.models import (
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
    SCHEMII_CONNECTION_OWNER_ID,
)
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import (
    ConnectionConflictError,
    ConnectionInUseError,
    ConnectionNotFoundError,
)
from schemii.common.metadata.crypto import CredentialCipher
from schemii.common.metadata.database import (
    MetadataMigrationError,
    MetadataMigrator,
    packaged_migrations,
)
from schemii.common.metadata.migrations import MIGRATION_PACKAGE as COMMON
from schemii.schemii.metadata import MIGRATION_PACKAGE as SCHEMII
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from schemii.schemer.metadata.migrations import MIGRATION_PACKAGE as SCHEMER
from schemii.schemoo.metadata.migrations import MIGRATION_PACKAGE as SCHEMOO
from schemii.schemoo.store import PostgresModelRepository


@pytest.fixture
def upgrade_database():
    # The disposable source role already needs CREATEDB for recovery tests.
    # Never migrate, reset or clean schemas on the supplied endpoint itself.
    dsn = os.environ.get("SCHEMII_TEST_SOURCE_DSN")
    password = os.environ.get("SCHEMII_TEST_SOURCE_PASSWORD")
    if not dsn or not password:
        pytest.skip("profile upgrade requires the disposable PostgreSQL source role")
    database = "profile_upgrade_" + uuid4().hex
    identifier = sql.Identifier(database)
    options = dict(
        password=password,
        connect_timeout=5,
        options="-c statement_timeout=30000 -c lock_timeout=2000",
    )

    def connect():
        return psycopg.connect(dsn, dbname=database, row_factory=dict_row, **options)

    with psycopg.connect(dsn, autocommit=True, **options) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(identifier)
        )
        try:
            with connect() as connection:
                assert connection.info.dbname == database
            yield connect
        finally:
            # No FORCE. A leaked session must remain a visible failure.
            admin.execute(sql.SQL("DROP DATABASE {}").format(identifier))


_ACTOR = "profile_author"
_PRIVATE = "pg_" + "1" * 32
_MANAGED = "pg_" + "2" * 32
_WORKSPACE = "ws_" + "3" * 32
_MODEL = "model_" + "4" * 32


def _populate(connection, key):
    # Use deployed SQL and the original credential context, independently of
    # the current profile models, repository writers and encryption helper.
    connection.execute(
        "INSERT INTO metadata.users (id, display_name) VALUES (%s, 'Author')",
        (_ACTOR,),
    )
    for owner, ownership, profile in (
        (_ACTOR, "user", _PRIVATE),
        (SCHEMII_CONNECTION_OWNER_ID, "schemii", _MANAGED),
    ):
        connection.execute(
            """INSERT INTO metadata.postgres_connections
               (id, owner_id, ownership, revision, name, host, port, database_name,
                username, ssl_mode, connect_timeout)
               VALUES (%s, %s, %s, 7, %s, 'db.example', 5433, 'Mixed.Case',
                       'Read Only', 'verify-ca', 9)""",
            (profile, owner, ownership, ownership),
        )
        nonce = os.urandom(12)
        context = f"schemii\0postgres-password\0{1}\0{owner}\0{profile}".encode()
        ciphertext = AESGCM(key).encrypt(nonce, ownership.encode(), context)
        connection.execute(
            """INSERT INTO metadata.postgres_connection_credentials
               (owner_id, connection_id, ciphertext, nonce, key_version)
               VALUES (%s, %s, %s, %s, 1)""",
            (owner, profile, ciphertext, nonce),
        )
    connection.execute(
        """INSERT INTO metadata.auth_accounts (user_id, username, password_hash)
           VALUES (%s, 'author', 'unused')""",
        (_ACTOR,),
    )
    connection.execute(
        """INSERT INTO metadata.auth_roles (id, name, capabilities)
           VALUES ('role_reader', 'Reader', '["schemii:access","schemoo:access"]')"""
    )
    connection.execute(
        "INSERT INTO metadata.auth_user_roles VALUES (%s, 'role_reader')", (_ACTOR,)
    )
    connection.execute(
        """INSERT INTO metadata.auth_role_connections
           (role_id, owner_id, connection_id, allow_authoring)
           VALUES ('role_reader', %s, %s, true)""",
        (SCHEMII_CONNECTION_OWNER_ID, _MANAGED),
    )
    connection.execute(
        """INSERT INTO schemii.workspaces (id, owner_id, revision, name)
           VALUES (%s, %s, 3, 'Saved workspace')""",
        (_WORKSPACE, _ACTOR),
    )
    connection.execute(
        """INSERT INTO schemii.workspace_targets
           (workspace_id, owner_id, connection_owner_id, connection_id, database_name, namespace)
           VALUES (%s, %s, %s, %s, 'Mixed.Case', 'Sales')""",
        (_WORKSPACE, _ACTOR, _ACTOR, _PRIVATE),
    )
    connection.execute(
        """INSERT INTO schemii.console_query_history (owner_id, workspace_id, sql, ran_at)
           VALUES (%s, %s, 'select "Order" from "Sales"."Orders"', now())""",
        (_ACTOR, _WORKSPACE),
    )
    connection.execute(
        """INSERT INTO schemoo.models
           (id, owner_id, connection_owner_id, connection_id, database, namespace,
            name, revision, layout_revision, explore_revision, definition, layout, explore)
           VALUES (%s, %s, %s, %s, 'Mixed.Case', 'Sales', 'Orders', 6, 4, 2,
                   '{"root":"o","nodes":[{"id":"o","table":"Orders","label":"Orders"}],
                     "exposedFields":[{"table":"o","column":"Order"}]}',
                   '{"positions":[{"id":"o","x":1,"y":2}]}', '{"root":"o","limit":23}')""",
        (_MODEL, _ACTOR, SCHEMII_CONNECTION_OWNER_ID, _MANAGED),
    )


def _saved_state(connection):
    # Compare every old column, including timestamps, encrypted bytes and JSON.
    state = {}
    for table in (
        "metadata.postgres_connections",
        "metadata.postgres_connection_credentials",
        "metadata.auth_role_connections",
        "metadata.auth_user_roles",
        "schemii.workspaces",
        "schemii.workspace_targets",
        "schemii.console_query_history",
        "schemoo.models",
    ):
        rows = connection.execute(
            sql.SQL("SELECT * FROM {} ORDER BY 1").format(
                sql.Identifier(*table.split("."))
            )
        ).fetchall()
        if table == "metadata.postgres_connections":
            for row in rows:
                row.pop("backend", None)
                row.pop("profile_version", None)
                for field in ("snapshot_id", "generation", "snapshot_sha256"):
                    assert row.pop(field, None) is None
        state[table] = rows
    return state


def _ledger(connection):
    return connection.execute(
        "SELECT * FROM metadata.schema_migrations ORDER BY version"
    ).fetchall()


@pytest.mark.parametrize("safety_first", [False, True])
def test_upgrade_preserves_saved_targets(upgrade_database, safety_first):
    connect = upgrade_database
    migrations = packaged_migrations((COMMON, SCHEMII, SCHEMOO, SCHEMER))
    original = migrations[:47]
    if safety_first:
        report, safety = original[45:]
        original = (
            *original[:45],
            replace(safety, version=46, name="0046_workspace_import_safety.sql"),
            replace(report, version=47, name="0047_console_report_origin.sql"),
        )
    previous = MetadataMigrator(connect, original)
    assert previous.migrate() == 47
    key = AESGCM.generate_key(bit_length=256)
    with connect() as connection:
        _populate(connection, key)
        before = _saved_state(connection)
        deployed = _ledger(connection)

    tagged = MetadataMigrator(connect, migrations[:48])
    assert tagged.migrate() == 48
    with connect() as connection:
        tagged_ledger = _ledger(connection)
        assert tagged_ledger[:47] == deployed
        assert _saved_state(connection) == before

    current = MetadataMigrator(connect, migrations)
    assert current.migrate() == len(migrations)
    for older in (previous, tagged):
        with pytest.raises(MetadataMigrationError, match="newer"):
            older.migrate()
    assert current.migrate() == len(migrations)
    with connect() as connection:
        ledger = _ledger(connection)
        assert ledger[:48] == tagged_ledger
        assert [(r["version"], r["name"], r["checksum"]) for r in ledger[47:]] == [
            (item.version, item.name, item.checksum) for item in migrations[47:]
        ]
        assert _saved_state(connection) == before
        assert (
            connection.execute(
                """SELECT count(*) AS total FROM metadata.postgres_connections
               WHERE backend = 'postgresql' AND profile_version = 1"""
            ).fetchone()["total"]
            == 2
        )
        for change in (
            "backend = 'sqlite'",
            "profile_version = 2",
            "host = NULL",
            "port = NULL",
            "port = 0",
            "database_name = NULL",
            "database_name = ''",
            "username = NULL",
            "ssl_mode = NULL",
            "ssl_mode = 'invalid'",
            "connect_timeout = NULL",
            "connect_timeout = 31",
            "snapshot_id = 'snapshot_' || repeat('a', 32)",
            "generation = 1",
            "snapshot_sha256 = repeat('b', 64)",
        ):
            with pytest.raises(psycopg.IntegrityError), connection.transaction():
                connection.execute("UPDATE metadata.postgres_connections SET " + change)

    repository = PostgresConnectionRepository(connect, CredentialCipher(key))
    workspaces = PostgresWorkspaceRepository(connect)
    models = PostgresModelRepository(connect)
    service = ConnectionService(repository, (workspaces, models))
    service.set_authority(AuthService(connect, enabled=True, setup_token="unused"))
    workspace = workspaces.get(_ACTOR, _WORKSPACE)
    model = models.get(_ACTOR, _MODEL)
    assert (workspace.connection_id, workspace.connection_owner_id) == (
        _PRIVATE,
        _ACTOR,
    )
    assert (model.connection_id, model.connection_owner_id) == (
        _MANAGED,
        SCHEMII_CONNECTION_OWNER_ID,
    )
    assert model.definition.root == "o" and model.explore.limit == 23
    with pytest.raises(ConnectionNotFoundError):
        repository.get(_ACTOR, _MANAGED)
    for product, saved in (("schemii", workspace), ("schemoo", model)):
        access = service.for_product(product)
        assert {p.id for p in access.list(_ACTOR)} == {_PRIVATE, _MANAGED}
        with access.use(_ACTOR, saved.connection_id) as target:
            assert (target.backend, target.profile_version) == ("postgresql", 1)
            assert target.owner_id == saved.connection_owner_id
            assert target.revision == 7 and target.database == saved.database
            assert target.password.get_secret_value() == target.ownership
        with pytest.raises(ConnectionInUseError):
            repository.update(
                saved.connection_owner_id,
                saved.connection_id,
                PostgresConnectionUpdate(expected_revision=7, database="another"),
            )
    with pytest.raises(ConnectionConflictError):
        repository.update(
            _ACTOR,
            _PRIVATE,
            PostgresConnectionUpdate(expected_revision=6, name="Stale"),
        )
    renamed = repository.update(
        _ACTOR, _PRIVATE, PostgresConnectionUpdate(expected_revision=7, name="Renamed")
    )
    assert renamed.revision == 8 and renamed.credential_stored
    with connect() as connection:
        assert (
            _saved_state(connection)["metadata.postgres_connection_credentials"]
            == (before["metadata.postgres_connection_credentials"])
        )
        connection.execute(
            "UPDATE metadata.auth_role_connections SET allow_authoring = false"
        )
    with pytest.raises(ConnectionNotFoundError):
        service.for_product("schemoo").get(_ACTOR, _MANAGED)
    assert service.for_product("schemii").get(_ACTOR, _PRIVATE) == renamed


def test_common_only_profile_storage(upgrade_database):
    connect = upgrade_database
    assert MetadataMigrator(connect, packaged_migrations((COMMON,))).migrate() == 1
    repository = PostgresConnectionRepository(connect, CredentialCipher(os.urandom(32)))
    profile = repository.create(
        _ACTOR,
        PostgresConnectionCreate(
            name="Private", host="db.example", database="Sales", username="reader"
        ),
    )
    assert (profile.backend, profile.profile_version) == ("postgresql", 1)
    assert repository.get(_ACTOR, profile.id) == profile
    assert repository.resolve(_ACTOR, profile.id).ownership == "user"
    repository.delete(_ACTOR, profile.id, profile.revision)
