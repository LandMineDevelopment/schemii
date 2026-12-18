"""Discover both real engines through the same durable accounts and profiles."""

from contextlib import closing
from dataclasses import dataclass
import sqlite3
from uuid import uuid4

import pytest

from schemii.common.auth.dependencies import AccountConnectionDependencies
from schemii.common.auth.service import AuthService, PROVISION_CAPABILITY
from schemii.common.backends import TargetOperation as Op, TargetResource
from schemii.common.connections.models import (
    SCHEMII_CONNECTION_OWNER_ID as POOL,
    ManagedSnapshotProfile,
    PostgresConnectionProfile,
)
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import (
    ConnectionInUseError,
    ConnectionNotFoundError,
)
from schemii.common.metadata.factory import create_metadata_repositories
from schemii.common.postgres import PsycopgPostgresGateway
from schemii.common.sqlite.errors import SnapshotError
from schemii.common.sqlite.snapshots import SnapshotRegistry
from tests.integration.test_metadata_runtime_limits import (
    MIGRATION_PACKAGES,
    assembled_source_database as assembled_source_database,
)
from tests.test_snapshot_service import _role
from tests.test_sqlite_snapshots import (
    _KEY,
    _database,
    _manifest,
    _publish,
    _snapshot,
    root as root,
)


def _services(metadata, root):
    auth = AuthService(metadata.connection_factory, enabled=True, setup_token="unused")
    service = ConnectionService(
        metadata.connections,
        (AccountConnectionDependencies(auth),),
        target_policy=metadata.target_policy,
        snapshot_registry=SnapshotRegistry(root),
    )
    service.set_authority(auth)
    return auth, service


@dataclass(frozen=True)
class _Targets:
    service: ConnectionService
    admin: str
    reader: str
    peer: str
    grant_roles: tuple[str, str]
    private: PostgresConnectionProfile
    managed: PostgresConnectionProfile
    snapshot: ManagedSnapshotProfile


@pytest.fixture
def targets(postgres_metadata, assembled_source_database, root):
    _publish(root)
    auth, service = _services(postgres_metadata.repositories, root)
    reader = postgres_metadata.owner_id
    admin, peer = uuid4().hex, uuid4().hex
    reader_role, peer_role = uuid4().hex, uuid4().hex
    # The peer has the same grants and product access, but on separate roles.
    roles = (
        _role(uuid4().hex, admin, PROVISION_CAPABILITY),
        _role(reader_role, reader, "schemii:access"),
        _role(uuid4().hex, peer, "schemii:access"),
        _role(peer_role, peer, "schemoo:access"),
    )
    grant_roles = (reader_role, peer_role)
    pool_ids = []
    try:
        with auth.store.transaction(write=True) as state:
            for user in (admin, reader, peer):
                state["users"][user] = dict(
                    id=user,
                    username=user,
                    display_name=user,
                    password_hash="unused",
                    is_admin=False,
                    disabled=False,
                )
            for role in roles:
                state["roles"][role["id"]] = role
        private = service.create(reader, assembled_source_database)
        managed = service.create_schemii_owned(assembled_source_database)
        pool_ids.append(managed.id)
        snapshot = service.register_snapshot(admin, _KEY, 1)
        pool_ids.append(snapshot.id)
        with service.snapshot_grant_guard():
            for profile in (managed, snapshot):
                grant = service.check_managed_operation(
                    admin, profile.id, Op.ASSIGN_ROLE
                )
                assert grant.identity == service.target_identity(profile)
            with auth.store.transaction(write=True) as state:
                for role_id in grant_roles:
                    state["roles"][role_id]["connections"] = [
                        dict(owner_id=POOL, connection_id=key, allow_authoring=True)
                        for key in pool_ids
                    ]
        yield _Targets(
            service, admin, reader, peer, grant_roles, private, managed, snapshot
        )
    finally:
        # The harness owns the reader and its private profile. The pool is shared.
        with postgres_metadata.connection_factory() as db:
            db.execute(
                "DELETE FROM metadata.auth_roles WHERE id = ANY(%s)",
                ([role["id"] for role in roles],),
            )
            db.execute(
                "DELETE FROM metadata.postgres_connections WHERE owner_id = %s AND id = ANY(%s)",
                (POOL, pool_ids),
            )
            db.execute(
                "DELETE FROM metadata.auth_accounts WHERE user_id = ANY(%s)",
                ([admin, reader, peer],),
            )
            db.execute(
                "DELETE FROM metadata.users WHERE id = ANY(%s)", ([admin, peer],)
            )


def _check_postgres(access, targets, gateway, source):
    assert {p.id for p in access.list(targets.reader)} == {
        targets.private.id,
        targets.managed.id,
    }
    for profile, owner in ((targets.private, targets.reader), (targets.managed, POOL)):
        with access.use_operation(
            targets.reader, profile.id, Op.TEST_CONNECTION, gateway
        ) as selected:
            assert selected.binding.identity.owner_id == owner
            assert selected.connection.password == source.password
            probe = selected.backend.test_connection()
            assert probe.ok and probe.database == source.database
        with access.use_operation(
            targets.reader, profile.id, Op.LIST_NAMESPACES, gateway
        ) as selected:
            assert ("public", False) in [
                (item.name, item.system) for item in selected.backend.list_namespaces()
            ]


def test_granted_discovery_and_split_role_isolation(targets, assembled_source_database):
    service = targets.service
    access = service.for_product("schemii")
    gateway = PsycopgPostgresGateway()
    saved = targets.snapshot
    assert access.list_snapshots(targets.reader) == [saved]
    with service.use_managed_test(targets.admin, saved.id, gateway) as admin:
        probe = admin.backend.test_connection()
        assert probe.ok and probe.database == saved.name
        assert probe.server_version == sqlite3.sqlite_version
    with access.use_operation(
        targets.reader, saved.id, Op.TEST_CONNECTION, gateway
    ) as selected:
        assert selected.binding.identity.resource == TargetResource(
            "sqlite", (_KEY,), 1
        )
        assert selected.backend.test_connection() == probe
    with access.use_operation(
        targets.reader, saved.id, Op.LIST_NAMESPACES, gateway
    ) as selected:
        (namespace,) = selected.backend.list_namespaces()
        assert (namespace.name, namespace.system) == ("main", False)

    with access.use_operation(
        targets.reader, saved.id, Op.CONSOLE_READ, gateway
    ) as selected:
        result = selected.backend.query(
            "SELECT value FROM main.items", guard=lambda: None
        )
        assert result.rows == (("A",),)
    for operation in (Op.BROWSE_ROWS, Op.CONSOLE_READ, Op.CSV_EXPORT):
        assert (
            access.check_operation(targets.reader, saved.id, operation)
            == selected.binding
        )
        with pytest.raises(ConnectionNotFoundError):
            access.check_operation(targets.peer, saved.id, operation)
    with pytest.raises(ConnectionTargetForbiddenError) as denied:
        with access.use_operation(targets.reader, saved.id, Op.RAW_SESSION, gateway):
            pytest.fail("managed snapshot reads enabled a raw session")
    assert denied.value.code == "target_operation_unsupported"
    assert not access.list_snapshots(targets.peer)
    assert not access.list(targets.peer)
    other = service.for_product("schemoo")
    assert other.list(targets.peer) == [targets.managed]
    with pytest.raises(ConnectionNotFoundError):
        other.check_operation(targets.peer, saved.id, Op.TEST_CONNECTION)
    for profile in (saved, targets.private, targets.managed):
        with pytest.raises(ConnectionNotFoundError):
            with access.use_operation(
                targets.peer, profile.id, Op.TEST_CONNECTION, gateway
            ):
                pytest.fail("private or split-role target became accessible")
    _check_postgres(access, targets, gateway, assembled_source_database)


def test_replacement_revocation_and_profile_removal(
    targets, postgres_metadata, assembled_source_database, root, tmp_path
):
    saved = targets.snapshot
    gateway = PsycopgPostgresGateway()
    access = targets.service.for_product("schemii")
    binding = access.check_operation(targets.reader, saved.id, Op.LIST_NAMESPACES)
    original = _database(root).read_bytes()

    # Simulate a restart with the same ID, generation, label and schema, but new rows.
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    item = _snapshot(replacement, "B")
    _manifest(replacement, [{**item, "label": saved.name}])
    with closing(
        create_metadata_repositories(
            postgres_metadata.environment, migration_packages=MIGRATION_PACKAGES
        )
    ) as reopened:
        auth, restarted = _services(reopened, replacement)
        current = restarted.for_product("schemii")
        assert saved in restarted.list_managed_snapshots(targets.admin)
        with pytest.raises(SnapshotError) as stale:
            with current.use_operation(
                targets.reader, saved.id, Op.LIST_NAMESPACES, gateway, expected=binding
            ):
                pytest.fail("substituted a different file for a saved grant")
        assert stale.value.code == "snapshot_stale"
        with pytest.raises(SnapshotError) as stale:
            restarted.check_managed_operation(targets.admin, saved.id, Op.ASSIGN_ROLE)
        assert stale.value.code == "snapshot_stale"
        with pytest.raises(ConnectionInUseError) as blocked:
            restarted.delete_snapshot(targets.admin, saved.id, saved.revision)
        assert blocked.value.dependencies == {"account_roles": 2}

        # Revoke after successful discovery but before the original service delivers it.
        with pytest.raises(ConnectionNotFoundError):
            with access.use_operation(
                targets.reader, saved.id, Op.LIST_NAMESPACES, gateway, expected=binding
            ) as selected:
                assert selected.backend.list_namespaces()
                with auth.store.transaction(write=True) as state:
                    for role_id in targets.grant_roles:
                        role = state["roles"][role_id]
                        role["connections"] = [
                            g
                            for g in role["connections"]
                            if g["connection_id"] != saved.id
                        ]
        assert not current.list_snapshots(targets.reader)
        with pytest.raises(ConnectionNotFoundError):
            access.check_operation(
                targets.reader, saved.id, Op.LIST_NAMESPACES, expected=binding
            )
        targets.service.delete_snapshot(targets.admin, saved.id, saved.revision)
        assert saved.id not in {
            p.id for p in restarted.list_managed_snapshots(targets.admin)
        }
        assert _database(root).read_bytes() == original
        _check_postgres(current, targets, gateway, assembled_source_database)
