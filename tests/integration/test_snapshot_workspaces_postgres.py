"""Real metadata transactions on a fresh, test-owned disposable database."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from threading import Event
from time import monotonic, sleep

from psycopg.errors import CheckViolation, ForeignKeyViolation, RestrictViolation
import pytest

from schemii.common.auth.service import AuthService
from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.operations import TargetBinding, TargetOperation
from schemii.common.connections.policy import InternalOnlyConnectionTargetPolicy
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import ConnectionInUseError
from schemii.common.metadata.crypto import CredentialCipher
from schemii.common.metadata.database import MetadataMigrator, packaged_migrations
from schemii.common.metadata.migrations import MIGRATION_PACKAGE as COMMON
from schemii.common.sqlite.adapter import SQLiteAdapter
from schemii.common.sqlite.reader import ReadBudget, SnapshotReadError
from schemii.schemii.metadata import MIGRATION_PACKAGE as SCHEMII
from schemii.schemii.workspaces.models import (
    SchemiiWorkspaceLayoutUpdate,
    WorkspaceCreateRecord,
)
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from schemii.schemii.workspaces.store import (
    SnapshotLayoutError,
    WorkspaceConflictError,
    WorkspaceLayoutGuard,
    WorkspaceLimitError,
    WorkspaceNotFoundError,
    WorkspaceTarget,
)
from schemii.schemer.metadata.migrations import MIGRATION_PACKAGE as SCHEMER
from schemii.schemoo.metadata.migrations import MIGRATION_PACKAGE as SCHEMOO
from tests.integration.test_target_profiles_postgres import (
    upgrade_database as upgrade_database,
)
from tests.test_snapshot_workspaces import PROFILE, TABLE, catalog_json, layout, save


@pytest.fixture
def managed(upgrade_database):
    connect = upgrade_database
    MetadataMigrator(
        connect, packaged_migrations((COMMON, SCHEMII, SCHEMOO, SCHEMER))
    ).migrate()
    profiles = PostgresConnectionRepository(connect, CredentialCipher(os.urandom(32)))
    profile = profiles.create_snapshot(PROFILE, sha256="d" * 64)
    with connect() as db:
        db.execute(
            "INSERT INTO metadata.users(id, display_name) VALUES ('author','Author')"
        )
        db.execute("""INSERT INTO metadata.auth_accounts(user_id, username, password_hash)
                      VALUES ('author', 'author', 'unused')""")
        db.execute("""INSERT INTO metadata.auth_roles(id, name, capabilities)
                      VALUES ('reader','Reader','["schemii:access"]'),
                             ('other','Other','["schemii:access"]')""")
        db.execute("""INSERT INTO metadata.auth_user_roles VALUES
                     ('author', 'reader'), ('author', 'other')""")
        db.execute(
            """INSERT INTO metadata.auth_role_connections
                   (role_id, owner_id, connection_id, allow_authoring)
                   VALUES ('reader', %s, %s, true)""",
            (POOL, profile.id),
        )
    return (
        connect,
        profiles,
        TargetBinding("author", "schemii", SQLiteAdapter.identity_for(profile)),
    )


def test_reopen_preserves_exact_private_source_and_no_nested_checkout(managed):
    connect, _, binding = managed
    checkouts = []

    def one_slot():
        assert all(db.closed for db in checkouts)
        checkouts.append(connect())
        return checkouts[-1]

    auth = AuthService(one_slot, enabled=True, setup_token="unused")

    def authorize(current):
        binding.require_current(current)
        assert auth.connection_access("author", current.identity.profile_id, "schemii")

    repository = PostgresWorkspaceRepository(one_slot)
    saved = save(repository, binding, authorize=authorize)
    assert not repository.list("author")
    assert not repository.list_snapshots("other")
    for read in (repository.get, repository.get_target):
        with pytest.raises(WorkspaceNotFoundError):
            read("author", saved.id)
    with pytest.raises(WorkspaceNotFoundError):
        repository.get_snapshot("other", saved.id, authorize=authorize)
    with pytest.raises(SnapshotLayoutError):
        repository.update_snapshot_layout(
            "author", saved.id, layout("idx"), authorize=authorize
        )
    updated = repository.update_snapshot_layout(
        "author", saved.id, layout(), authorize=authorize
    )
    reopened = PostgresWorkspaceRepository(one_slot)
    assert reopened.get_snapshot("author", saved.id, authorize=authorize) == updated
    assert save(reopened, binding, authorize=authorize) == updated
    assert reopened.list_snapshots("author") == [updated.summary()]
    assert updated.catalog_json == saved.catalog_json == catalog_json(binding)
    assert updated.revision == 2 and updated.tables[0].name == TABLE
    assert updated.binding == binding and updated.fingerprint == saved.fingerprint
    assert all(db.closed for db in checkouts)
    with pytest.raises(WorkspaceConflictError):
        reopened.update_snapshot_layout(
            "author", saved.id, layout(), authorize=authorize
        )
    with pytest.raises(WorkspaceConflictError):
        reopened.delete_snapshot("author", saved.id, 1)
    with connect() as db:
        row = db.execute(
            "SELECT * FROM schemii.snapshot_workspaces WHERE id = %s", (saved.id,)
        ).fetchone()
        assert "d" * 64 not in repr(row) and "snapshot_sha256" not in row
        assert row["position_count"] == 1
        for change in (
            "generation = 2",
            "catalog = '{}'::json",
            "owner_id = 'other'",
            "fingerprint = repeat('b', 64)",
        ):
            with pytest.raises(CheckViolation), db.transaction():
                db.execute(
                    "UPDATE schemii.snapshot_workspaces SET "
                    + change
                    + " WHERE id = %s",
                    (saved.id,),
                )


def test_idempotent_import_and_quota_serialization_across_workspace_kinds(managed):
    connect, profiles, binding = managed
    repository = PostgresWorkspaceRepository(
        connect, max_workspaces_per_owner=2, max_table_positions_per_owner=1
    )
    with ThreadPoolExecutor(max_workers=3) as workers:
        results = list(workers.map(lambda _: save(repository, binding), range(3)))
    assert len(set(item.id for item in results)) == 1
    saved = results[0]
    connections = ConnectionService(
        profiles,
        (repository,),
        target_policy=InternalOnlyConnectionTargetPolicy.from_hosts(
            ("application-postgres",)
        ),
    )
    connections.set_authority(AuthService(connect, enabled=True, setup_token="unused"))
    profile = connections.create(
        "author",
        PostgresConnectionCreate(
            name="Orders",
            host="application-postgres",
            database="demo",
            username="reader",
            password="unused",
        ),
    )
    access = connections.for_product("schemii")
    pg_binding = access.check_operation(
        "author", profile.id, TargetOperation.INSPECT_CATALOG
    )
    pg = repository.create(
        "author",
        WorkspaceCreateRecord(
            connection_owner_id=profile.owner_id,
            connection_id=profile.id,
            database=profile.database,
            namespace="public",
        ),
        expected_connection_revision=profile.revision,
    )
    with pytest.raises(WorkspaceLimitError):
        repository.create("author", WorkspaceCreateRecord())
    with pytest.raises(WorkspaceLimitError):
        save(repository, binding, document=catalog_json(binding, "e" * 64))
    assert save(repository, binding) == saved
    request = SchemiiWorkspaceLayoutUpdate(
        expected_revision=pg.revision,
        expected_connection_revision=profile.revision,
        tables=[{"name": "orders", "x": 0, "y": 0}],
    )

    def authorize_layout(locked):
        assert locked is not None
        access.check_operation(
            "author",
            profile.id,
            TargetOperation.INSPECT_CATALOG,
            expected=pg_binding,
            locked=locked,
        )

    guard = WorkspaceLayoutGuard(
        target=WorkspaceTarget.from_workspace(pg), authorize=authorize_layout
    )
    repository.update_snapshot_layout(
        "author", saved.id, layout(), authorize=binding.require_current
    )
    with pytest.raises(WorkspaceLimitError):
        repository.update_layout("author", pg.id, request, guard=guard)
    repository.update_snapshot_layout(
        "author",
        saved.id,
        layout().model_copy(update={"expected_revision": 2, "tables": ()}),
        authorize=binding.require_current,
    )
    repository.update_layout("author", pg.id, request, guard=guard)
    with pytest.raises(WorkspaceLimitError):
        repository.update_snapshot_layout(
            "author", saved.id, layout(revision=3), authorize=binding.require_current
        )


def test_same_role_grant_profile_and_revision_are_rechecked_and_revoked_owner_can_remove(
    managed,
):
    connect, profiles, binding = managed
    repository = PostgresWorkspaceRepository(connect)
    ConnectionService(profiles, (repository,))
    identity = binding.identity
    for invalid in (
        replace(identity, revision=2),
        replace(identity, resource=replace(identity.resource, generation=1)),
        replace(
            identity,
            resource=replace(identity.resource, parts=("snapshot_" + "b" * 32,)),
        ),
    ):
        with pytest.raises(WorkspaceNotFoundError):
            save(repository, replace(binding, identity=invalid))
    saved = save(repository, binding)
    for revoke, restore in (
        (
            "UPDATE metadata.auth_accounts SET disabled=true",
            "UPDATE metadata.auth_accounts SET disabled=false",
        ),
        (
            "UPDATE metadata.auth_roles SET capabilities='[]' WHERE id='reader'",
            """UPDATE metadata.auth_roles SET capabilities='["schemii:access"]' WHERE id='reader'""",
        ),
        (
            "DELETE FROM metadata.auth_user_roles WHERE role_id='reader'",
            "INSERT INTO metadata.auth_user_roles VALUES ('author', 'reader')",
        ),
        (
            "UPDATE metadata.auth_role_connections SET allow_authoring=false",
            "UPDATE metadata.auth_role_connections SET allow_authoring=true",
        ),
    ):
        with connect() as db:
            db.execute(revoke)
        with pytest.raises(WorkspaceNotFoundError):
            repository.get_snapshot(
                "author", saved.id, authorize=binding.require_current
            )
        with pytest.raises(WorkspaceNotFoundError):
            save(repository, binding)
        with connect() as db:
            db.execute(restore)
        assert (
            repository.get_snapshot(
                "author", saved.id, authorize=binding.require_current
            )
            == saved
        )
    with connect() as db:
        db.execute("DELETE FROM metadata.auth_role_connections WHERE role_id='reader'")
        # PostgreSQL 18 distinguishes explicit RESTRICT (23001) from NO ACTION.
        expected = (
            RestrictViolation
            if db.info.server_version >= 180000
            else ForeignKeyViolation
        )
        with pytest.raises(expected) as violation, db.transaction():
            db.execute(
                "DELETE FROM metadata.postgres_connections WHERE id=%s",
                (identity.profile_id,),
            )
        assert violation.value.diag.table_name == "snapshot_workspaces"
    dependencies = repository.dependencies_for_connection(POOL, identity.profile_id)
    assert [item.resource_id for item in dependencies] == [saved.id]
    assert repository.count_for_connection(POOL, identity.profile_id) == 1
    assert repository.count_for_connection("author", identity.profile_id) == 0
    with pytest.raises(ConnectionInUseError) as blocked:
        profiles.delete_snapshot(identity.profile_id, 1)
    assert blocked.value.dependencies == {"schemiiWorkspaces": 1}
    with pytest.raises(WorkspaceNotFoundError):
        repository.delete_snapshot("other", saved.id, 1)
    repository.delete_snapshot("author", saved.id, 1)
    profiles.delete_snapshot(identity.profile_id, 1)


def _wait_for_blocked_writer(blocker, pending):
    deadline = monotonic() + 1.5
    while monotonic() < deadline:
        if (
            pending
            and blocker.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s)) AS blocked",
                (pending[0],),
            ).fetchone()["blocked"]
        ):
            return
        sleep(0.01)
    pytest.fail("Writer did not block on the owned metadata row")


@pytest.mark.parametrize("lock", ["owner", "grant"])
def test_cancelled_snapshot_open_while_waiting_never_commits(managed, lock):
    connect, _, binding = managed
    budget = ReadBudget.start()
    pending = []

    def writer_connection():
        db = connect()
        pending.append(db.info.backend_pid)
        return db

    writer = PostgresWorkspaceRepository(writer_connection)
    with ThreadPoolExecutor(max_workers=1) as workers:
        with connect() as blocker:
            blocker.execute(
                "SELECT id FROM metadata.users WHERE id='author' FOR UPDATE"
                if lock == "owner"
                else "SELECT role_id FROM metadata.auth_role_connections "
                "WHERE role_id='reader' FOR UPDATE"
            )
            waiting = workers.submit(save, writer, binding, budget=budget)
            _wait_for_blocked_writer(blocker, pending)
            budget.cancel.cancel()
        with pytest.raises(SnapshotReadError) as stopped:
            waiting.result(timeout=3)
    assert stopped.value.code == "snapshot_cancelled"
    assert len(pending) == 1
    reader = PostgresWorkspaceRepository(connect)
    assert not reader.list_snapshots("author")
    assert save(reader, binding).revision == 1


@pytest.mark.parametrize("update", [False, True])
def test_grant_revoked_while_waiting_for_quota_lock_prevents_save(managed, update):
    connect, _, binding = managed
    reader = PostgresWorkspaceRepository(connect)
    original = save(reader, binding) if update else None
    admission = Event()
    pending = []

    def authorize(current):
        binding.require_current(current)
        admission.set()

    def writer_connection():
        db = connect()
        if admission.is_set():
            pending.append(db.info.backend_pid)
        return db

    def write():
        writer = PostgresWorkspaceRepository(writer_connection)
        if original:
            return writer.update_snapshot_layout(
                "author", original.id, layout(), authorize=authorize
            )
        return save(writer, binding, authorize=authorize)

    with ThreadPoolExecutor(max_workers=1) as workers:
        with connect() as blocker:
            blocker.execute(
                "SELECT id FROM metadata.users WHERE id='author' FOR UPDATE"
            )
            waiting = workers.submit(write)
            assert admission.wait(timeout=2)
            _wait_for_blocked_writer(blocker, pending)
            blocker.execute(
                "DELETE FROM metadata.auth_role_connections WHERE role_id='reader'"
            )
        with pytest.raises(WorkspaceNotFoundError):
            waiting.result(timeout=3)
    assert reader.list_snapshots("author") == ([original.summary()] if original else [])
