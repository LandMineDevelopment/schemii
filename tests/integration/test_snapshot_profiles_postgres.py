"""Check both repository and SQL boundaries on disposable metadata databases."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
from psycopg.errors import CheckViolation, ForeignKeyViolation
import pytest

from schemii.common.auth.dependencies import AccountConnectionDependencies
from schemii.common.auth.service import AuthService, PROVISION_CAPABILITY
from schemii.common.connections.models import (
    SCHEMII_CONNECTION_OWNER_ID as POOL,
    ManagedSnapshotMetadata,
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
)
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import (
    ConnectionConflictError,
    ConnectionInUseError,
    ConnectionLimitError,
    ConnectionNotFoundError,
)
from schemii.common.metadata.crypto import CredentialCipher
from schemii.common.metadata.database import MetadataMigrator, packaged_migrations
from schemii.common.metadata.migrations import MIGRATION_PACKAGE as COMMON
from schemii.common.sqlite.reader import ReadBudget, SnapshotReadError
from schemii.common.sqlite.snapshots import SnapshotRegistry
from schemii.schemii.metadata import MIGRATION_PACKAGE as SCHEMII
from schemii.schemer.metadata.migrations import MIGRATION_PACKAGE as SCHEMER
from schemii.schemoo.metadata.migrations import MIGRATION_PACKAGE as SCHEMOO
from tests.integration.test_metadata_target_checks_postgres import _wait_for_writer
from tests.integration.test_target_profiles_postgres import (
    upgrade_database as upgrade_database,
)
from tests.test_snapshot_service import _role, _service
from tests.test_sqlite_snapshots import _KEY, _publish, root as root


_REQUEST = ManagedSnapshotMetadata(
    name="Résumé",
    backend="sqlite",
    profile_version=1,
    snapshot_id="snapshot_" + "a" * 32,
    generation=1,
)
_DIGEST = "b" * 64


@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize("change", ["demoted", "disabled", "unchanged"])
def test_snapshot_provisioning_after_writer_wait(
    upgrade_database, root, delete, change
):
    connect = upgrade_database
    MetadataMigrator(
        connect, packaged_migrations((COMMON, SCHEMII, SCHEMOO, SCHEMER))
    ).migrate()
    _publish(root)
    auth = AuthService(connect, enabled=True, setup_token="unused")
    actor, role = uuid4().hex, uuid4().hex
    with auth.store.transaction(write=True) as state:
        state["users"][actor] = dict(
            id=actor,
            username=actor,
            display_name=actor,
            password_hash="unused",
            is_admin=False,
            disabled=False,
        )
        state["roles"][role] = _role(role, actor, PROVISION_CAPABILITY)
    store = PostgresConnectionRepository(connect, CredentialCipher(os.urandom(32)))
    service = _service(auth, store, SnapshotRegistry(root))
    saved = service.register_snapshot(actor, _KEY, 1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with connect() as peer:
            if delete:
                peer.execute(
                    "SELECT id FROM metadata.postgres_connections WHERE id=%s FOR UPDATE",
                    (saved.id,),
                )
                pending = pool.submit(service.delete_snapshot, actor, saved.id, 1)
            else:
                peer.execute(
                    "SELECT id FROM metadata.users WHERE id=%s FOR UPDATE", (POOL,)
                )
                pending = pool.submit(service.register_snapshot, actor, _KEY, 1)
            _wait_for_writer(peer, pending)
            if change == "demoted":
                peer.execute(
                    "DELETE FROM metadata.auth_user_roles WHERE user_id=%s AND role_id=%s",
                    (actor, role),
                )
            elif change == "disabled":
                peer.execute(
                    "UPDATE metadata.auth_accounts SET disabled=true WHERE user_id=%s",
                    (actor,),
                )
        if change == "unchanged":
            pending.result(timeout=5)
            assert len(store.list_snapshots()) == (0 if delete else 2)
        else:
            with pytest.raises(ConnectionTargetForbiddenError) as error:
                pending.result(timeout=5)
            assert error.value.code == "target_operation_forbidden"
            assert store.list_snapshots() == [saved]


@pytest.mark.parametrize("delete", [False, True])
def test_snapshot_stop_after_sql_rolls_back_before_commit(upgrade_database, delete):
    connect = upgrade_database
    MetadataMigrator(
        connect, packaged_migrations((COMMON, SCHEMII, SCHEMOO, SCHEMER))
    ).migrate()
    cipher = CredentialCipher(os.urandom(32))
    store = PostgresConnectionRepository(connect, cipher)
    saved = store.create_snapshot(_REQUEST, sha256=_DIGEST)
    budget = ReadBudget.start()
    writer = connect()

    @contextmanager
    def cursor():
        with writer.cursor() as current:
            yield current
        budget.cancel.cancel()

    connection = SimpleNamespace(
        cursor=cursor,
        commit=writer.commit,
        rollback=writer.rollback,
        close=writer.close,
    )
    stopped = PostgresConnectionRepository(lambda: connection, cipher)
    with pytest.raises(SnapshotReadError) as error:
        if delete:
            stopped.delete_snapshot(saved.id, 1, check=budget.check)
        else:
            stopped.create_snapshot(_REQUEST, sha256=_DIGEST, check=budget.check)
    assert error.value.code == "snapshot_cancelled"
    assert writer.closed and store.list_snapshots() == [saved]
    store.delete_snapshot(saved.id, 1, check=ReadBudget.start().check)
    assert store.create_snapshot(
        _REQUEST, sha256=_DIGEST, check=ReadBudget.start().check
    )


def test_reopen_mixed_managed_pool_and_remove_snapshot_only_after_revocation(
    upgrade_database,
):
    connect = upgrade_database
    migrations = packaged_migrations((COMMON, SCHEMII, SCHEMOO, SCHEMER))
    MetadataMigrator(connect, migrations).migrate()
    cipher = CredentialCipher(os.urandom(32))
    repository = PostgresConnectionRepository(
        connect, cipher, max_connections_per_owner=2
    )
    pg_request = PostgresConnectionCreate(
        name="PG",
        host="db.example",
        database="reports",
        username="reader",
        password="test",
    )
    pg = repository.create(POOL, pg_request)
    saved = repository.create_snapshot(_REQUEST, sha256=_DIGEST)
    with pytest.raises(ConnectionLimitError):
        repository.create_snapshot(_REQUEST, sha256=_DIGEST)
    with pytest.raises(ConnectionLimitError):
        repository.create(POOL, pg_request)
    assert repository.create("actor", pg_request).ownership == "user"

    with connect() as db:
        db.execute("INSERT INTO metadata.auth_roles (id, name) VALUES ('r', 'Reader')")
        db.execute(
            """INSERT INTO metadata.auth_role_connections (role_id, owner_id, connection_id)
               VALUES ('r', %s, %s)""",
            (POOL, saved.id),
        )
        with pytest.raises(ForeignKeyViolation), db.transaction():
            db.execute(
                "DELETE FROM metadata.postgres_connections WHERE id = %s", (saved.id,)
            )

    reopened = PostgresConnectionRepository(connect, cipher)
    auth = AuthService(connect, enabled=True, setup_token="unused")
    ConnectionService(reopened, (AccountConnectionDependencies(auth),))
    assert reopened.list_snapshots() == [saved]
    assert reopened.get_snapshot(saved.id) == saved
    assert reopened.resolve_snapshot(saved.id).sha256 == _DIGEST
    assert _DIGEST not in saved.model_dump_json()
    assert reopened.list(POOL) == [pg]
    assert reopened.list_for_owners((POOL,)) == [pg]
    assert reopened.list_for_picker("other", {pg.id, saved.id}) == [pg]
    for operation in (
        lambda: reopened.get(POOL, saved.id),
        lambda: reopened.resolve(POOL, saved.id),
        lambda: reopened.update(
            POOL,
            saved.id,
            PostgresConnectionUpdate(expected_revision=1, password="test"),
        ),
        lambda: reopened.delete(POOL, saved.id, 1),
        lambda: reopened.delete_snapshot(pg.id, 1),
    ):
        with pytest.raises(ConnectionNotFoundError):
            operation()
    with pytest.raises(ConnectionConflictError):
        reopened.delete_snapshot(saved.id, 2)
    with pytest.raises(ConnectionInUseError) as error:
        reopened.delete_snapshot(saved.id, 1)
    assert error.value.dependencies == {"account_roles": 1}

    replacement = reopened.create_snapshot(
        _REQUEST.model_copy(update={"generation": 2**63 - 1}), sha256="c" * 64
    )
    assert saved.id != replacement.id
    with connect() as db:
        grant = db.execute(
            "DELETE FROM metadata.auth_role_connections WHERE role_id = 'r' RETURNING connection_id"
        ).fetchone()
        assert grant["connection_id"] == saved.id
    reopened.delete_snapshot(saved.id, 1)
    with pytest.raises(ConnectionNotFoundError):
        reopened.resolve_snapshot(saved.id)
    assert reopened.list_snapshots() == [replacement]
    assert reopened.resolve(POOL, pg.id).password.get_secret_value() == "test"


def test_database_rejects_untagged_mixed_rebound_and_credentialed_snapshots(
    postgres_metadata,
):
    key = "sqlite_" + uuid4().hex
    owner = postgres_metadata.owner_id
    fields = dict(
        id=key,
        owner_id=POOL,
        ownership="schemii",
        backend="sqlite",
        profile_version=1,
        name="Public",
        snapshot_id=_REQUEST.snapshot_id,
        generation=1,
        snapshot_sha256=_DIGEST,
    )
    with (
        postgres_metadata.connection_factory() as db,
        db.transaction(force_rollback=True),
    ):
        db.execute(
            "INSERT INTO metadata.users (id, display_name) VALUES (%s, 'Other')",
            (owner,),
        )

        def insert(values):
            db.execute(
                sql.SQL(
                    "INSERT INTO metadata.postgres_connections ({}) VALUES ({})"
                ).format(
                    sql.SQL(", ").join(map(sql.Identifier, values)),
                    sql.SQL(", ").join(sql.Placeholder() for _ in values),
                ),
                tuple(values.values()),
            )

        for change in (
            {"owner_id": owner, "ownership": "user"},
            {"backend": "postgresql"},
            {"backend": "unknown"},
            {"profile_version": 2},
            {"id": "pg_" + uuid4().hex},
            {"id": "sqlite_" + "A" * 32},
            {"snapshot_id": None},
            {"snapshot_id": key},
            {"generation": None},
            {"generation": 0},
            {"snapshot_sha256": None},
            {"snapshot_sha256": "A" * 64},
            {"name": "file:test"},
            {"name": "path／test"},
            {"name": "．．"},
            {"host": "db"},
            {"port": 1},
            {"database_name": "db"},
            {"username": "reader"},
            {"ssl_mode": "require"},
            {"connect_timeout": 1},
        ):
            with pytest.raises(CheckViolation), db.transaction():
                insert({**fields, **change})
        with pytest.raises(CheckViolation), db.transaction():
            insert(
                {
                    k: v
                    for k, v in fields.items()
                    if k not in {"backend", "profile_version"}
                }
            )
        insert(fields)
        for column, value in (
            ("id", "sqlite_" + uuid4().hex),
            ("snapshot_id", "snapshot_" + uuid4().hex),
            ("generation", 2),
            ("snapshot_sha256", "c" * 64),
        ):
            with pytest.raises(CheckViolation), db.transaction():
                db.execute(
                    sql.SQL(
                        "UPDATE metadata.postgres_connections SET {} = %s WHERE id = %s"
                    ).format(sql.Identifier(column)),
                    (value, key),
                )
        with pytest.raises(CheckViolation), db.transaction():
            db.execute(
                """INSERT INTO metadata.postgres_connection_credentials
                   (owner_id, connection_id, ciphertext, nonce, key_version)
                   VALUES (%s, %s, %s, %s, 1)""",
                (POOL, key, bytes(17), bytes(12)),
            )
