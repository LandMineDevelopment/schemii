"""Managed snapshot discovery against real, disposable SQLite backups."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
import sqlite3
from threading import Event
from time import monotonic
from unittest.mock import Mock

import pytest

from schemii.common.auth.dependencies import AccountConnectionDependencies
from schemii.common.auth.service import AuthService, PROVISION_CAPABILITY
from schemii.common.backends import (
    BackendUnavailableError,
    TargetOperation as Op,
    TargetResource,
)
from schemii.common.connections import snapshots
from schemii.common.connections.models import (
    SCHEMII_CONNECTION_OWNER_ID as POOL,
    ManagedSnapshotMetadata,
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
)
from schemii.common.connections.operations import AuthorizedSnapshot, TargetChangedError
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.service import ConnectionService, LockedConnection
from schemii.common.connections.store import (
    ConnectionConflictError,
    ConnectionInUseError,
    ConnectionNotFoundError,
    InMemoryConnectionRepository,
)
from schemii.common.sqlite import reader
from schemii.common.sqlite.adapter import SQLiteAdapter
from schemii.common.sqlite.errors import SnapshotError
from schemii.common.sqlite.reader import ReadCancellation, SnapshotReadError
from schemii.common.sqlite.snapshots import SnapshotRegistry
from tests.test_sqlite_snapshots import _KEY, _database, _publish, root as root


def _role(name, member, *capabilities):
    return dict(
        id=name,
        name=name,
        user_ids=[member],
        capabilities=list(capabilities),
        connections=[],
        dashboards=[],
    )


@pytest.fixture
def auth():
    authority = AuthService(enabled=True, setup_token="unused")
    with authority.store.transaction(write=True) as state:
        for user in ("admin", "reader", "stranger"):
            state["users"][user] = dict(
                id=user,
                username=user,
                display_name=user,
                disabled=False,
                is_admin=False,
            )
        state["roles"]["admins"] = _role("admins", "admin", PROVISION_CAPABILITY)
        state["roles"]["readers"] = _role(
            "readers",
            "reader",
            "schemii:access",
            "schemoo:access",
            "schemer:access",
            "schemer:author",
        )
    return authority


def _grant(auth, profile):
    with auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["connections"].append(
            dict(owner_id=POOL, connection_id=profile.id, allow_authoring=True)
        )


def _revoke(auth):
    with auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["connections"].clear()


def _service(auth, store, registry=None):
    service = ConnectionService(
        store,
        (AccountConnectionDependencies(auth),),
        snapshot_registry=registry,
    )
    service.set_authority(auth)
    return service


@pytest.fixture
def store():
    return InMemoryConnectionRepository()


@pytest.fixture
def service(auth, store, root):
    _publish(root)
    return _service(auth, store, SnapshotRegistry(root))


@pytest.fixture
def profile(auth, service):
    saved = service.register_snapshot("admin", _KEY, 1)
    _grant(auth, saved)
    return saved


def test_assembly_accepts_only_an_explicit_operator_mount(monkeypatch):
    key = "SCHEMII_SQLITE_SNAPSHOT_ROOT"
    registry = Mock()
    monkeypatch.setattr(snapshots, "SnapshotRegistry", registry)
    monkeypatch.delenv(key, raising=False)
    assert snapshots.snapshot_registry_from_environment() is None
    monkeypatch.setenv(key, "")
    assert snapshots.snapshot_registry_from_environment() is None
    mount = "/run/schemii/snapshots"
    for value in (
        "data",
        "file:target",
        "/tmp/other",
        mount + "/",
        mount + "/../snapshots",
    ):
        monkeypatch.setenv(key, value)
        with pytest.raises(SnapshotError) as caught:
            snapshots.snapshot_registry_from_environment()
        assert caught.value.code == "snapshot_unavailable"
        assert value not in str(caught.value)
    registry.assert_not_called()
    monkeypatch.setenv(key, mount)
    assert snapshots.snapshot_registry_from_environment() is registry.return_value
    registry.assert_called_once_with(Path(mount))


def test_opt_out_keeps_only_admin_retirement_and_postgres(auth, store):
    profile = store.create_snapshot(
        ManagedSnapshotMetadata(
            backend="sqlite",
            profile_version=1,
            snapshot_id=_KEY,
            generation=1,
            name="Old",
        ),
        sha256="a" * 64,
    )
    _grant(auth, profile)
    service = _service(auth, store)
    access = service.for_product("schemii")
    assert access.list_snapshots("reader") == []
    assert service.list_managed_snapshots("admin") == [profile]
    for action in (
        lambda: service.list_available_snapshots("admin"),
        lambda: service.refresh_snapshots("admin"),
        lambda: service.register_snapshot("admin", _KEY, 1),
        lambda: service.check_managed_operation("admin", profile.id, Op.ASSIGN_ROLE),
        lambda: access.check_operation("reader", profile.id, Op.TEST_CONNECTION),
        lambda: service.target_identity(profile),
    ):
        with pytest.raises(BackendUnavailableError):
            action()
    with pytest.raises(BackendUnavailableError):
        with service.use_managed_test("admin", profile.id, Mock()):
            pytest.fail("bound a disabled adapter")
    pg = service.create(
        "reader",
        PostgresConnectionCreate(
            name="Existing",
            host="db",
            database="sales",
            username="app",
        ),
    )
    assert access.list("reader") == [pg]
    _revoke(auth)
    service.delete_snapshot("admin", profile.id, 1)
    assert not service.list_managed_snapshots("admin")


def test_registration_probes_and_inventory_never_disclose_private_evidence(
    root,
    service,
    store,
    profile,
):
    gateway = Mock()
    access = service.for_product("schemii")
    digest = store.resolve_snapshot(profile.id).sha256
    (entry,) = service.list_available_snapshots("admin")
    assert profile.name == entry.label
    assert entry.snapshot_id == _KEY and entry.generation == 1
    assert service.list_managed_snapshots("admin") == [profile]
    assert access.list_snapshots("reader") == [profile]
    assert not access.list_snapshots("stranger")
    assert not access.list_snapshots("admin")
    assert not access.list("reader") and not service.list_schemii_owned()
    assert service.backends.for_profile(profile) is SQLiteAdapter
    assert (
        service.backends.for_target(store.resolve_snapshot(profile.id)) is SQLiteAdapter
    )
    assert service.target_identity(profile).resource == TargetResource(
        "sqlite", (_KEY,), 1
    )
    grant = service.check_managed_operation("admin", profile.id, Op.ASSIGN_ROLE)
    assert grant.identity == service.target_identity(profile)
    assert grant.identity.owner_id == POOL and grant.identity.role == "read_only"
    with service.use_managed_test("admin", profile.id, gateway) as admin:
        assert isinstance(admin, AuthorizedSnapshot)
        assert not hasattr(admin, "connection")
        assert admin.binding == grant
        probe = admin.backend.test_connection()
        assert probe.ok and probe.database == entry.label
        assert probe.server_version == sqlite3.sqlite_version
        with pytest.raises(ConnectionTargetForbiddenError):
            admin.backend.list_namespaces()
    binding = access.check_operation("reader", profile.id, Op.TEST_CONNECTION)
    assert binding.actor_id == "reader" and binding.product == "schemii"
    assert binding.identity == grant.identity
    with access.use_operation(
        "reader", profile.id, Op.TEST_CONNECTION, gateway, expected=binding
    ) as test:
        assert test.backend.test_connection() == probe
    with access.use_operation(
        "reader", profile.id, Op.LIST_NAMESPACES, gateway, expected=binding
    ) as target:
        (namespace,) = target.backend.list_namespaces()
        assert asdict(namespace) == {"name": "main", "system": False}
        with pytest.raises(ConnectionTargetForbiddenError):
            target.backend.test_connection()
    assert not gateway.mock_calls
    public = (
        repr((entry, grant, target, target.backend, namespace, probe))
        + profile.model_dump_json()
    )
    assert digest not in public and str(root) not in public and "sha256" not in public
    # The reader must not be reusable outside the authorized context.
    with pytest.raises(SnapshotReadError) as error:
        target.backend.list_namespaces()
    assert error.value.code == "snapshot_stale"


def test_postgres_writer_cannot_authorize_a_snapshot(
    service, profile, store, monkeypatch
):
    access = service.for_product("schemii")
    pg = service.create(
        "reader",
        PostgresConnectionCreate(
            name="Reports", host="db", database="sales", username="app"
        ),
    )
    snapshot = access.check_operation("reader", profile.id, Op.TEST_CONNECTION)
    postgres = access.check_operation("reader", pg.id, Op.TEST_CONNECTION)
    cursor = Mock()
    locked = LockedConnection(cursor, pg)
    # Neither a nested lookup nor a grant query on the writer is appropriate
    # for a snapshot ID, a substituted profile or incompatible retained evidence.
    monkeypatch.setattr(access, "get", Mock(side_effect=AssertionError))
    monkeypatch.setattr(store, "resolve_snapshot", Mock(side_effect=AssertionError))
    for key, supplied in (
        (profile.id, pg),
        (profile.id, pg.model_copy(update={"id": profile.id})),
        (pg.id, profile.model_copy(update={"id": pg.id})),
        (pg.id, pg.model_copy(update={"backend": "sqlite"})),
    ):
        with pytest.raises(ConnectionNotFoundError):
            access.check_operation(
                "reader",
                key,
                Op.TEST_CONNECTION,
                locked=LockedConnection(cursor, supplied),
            )
    for identity in (
        snapshot.identity,
        replace(snapshot.identity, profile_id=pg.id),
        replace(postgres.identity, profile_id=profile.id),
    ):
        with pytest.raises(TargetChangedError):
            access.check_operation(
                "reader",
                pg.id,
                Op.TEST_CONNECTION,
                expected=replace(postgres, identity=identity),
                locked=locked,
            )
    cursor.execute.assert_not_called()
    assert (
        access.check_operation(
            "reader", pg.id, Op.TEST_CONNECTION, expected=postgres, locked=locked
        )
        == postgres
    )
    cursor.execute.assert_called_once()


def test_no_legacy_use_personal_access_or_postgres_mutations(
    service, profile, store, monkeypatch
):
    access = service.for_product("schemii")
    gateway = Mock()
    for method in ("get", "resolve", "update", "delete"):
        monkeypatch.setattr(store, method, Mock(side_effect=AssertionError))
    with pytest.raises(BackendUnavailableError):
        service.create("reader", profile)
    with pytest.raises(BackendUnavailableError):
        service.create_schemii_owned(profile)
    for action in (
        lambda: access.get("reader", profile.id),
        lambda: service.get_schemii_owned(profile.id),
        lambda: service.deletion_impact(POOL, profile.id),
        lambda: service.update_schemii_owned(
            profile.id, PostgresConnectionUpdate(expected_revision=1, name="changed")
        ),
        lambda: service.delete_schemii_owned(profile.id, 1),
        lambda: service.delete("reader", profile.id, 1),
    ):
        with pytest.raises(ConnectionNotFoundError):
            action()
    binding = access.check_operation("reader", profile.id, Op.TEST_CONNECTION)
    with pytest.raises(BackendUnavailableError):
        service.check_profile_operation(
            "stranger", "schemii", profile, Op.TEST_CONNECTION
        )
    for context in (
        access.use("reader", profile.id),
        service.use(POOL, profile.id),
        service.use_checked_operation(lambda: binding, Op.TEST_CONNECTION, gateway),
    ):
        with pytest.raises(ConnectionNotFoundError):
            with context:
                pytest.fail("passed snapshot to a PostgreSQL consumer")
    assert store.get_snapshot(profile.id) == profile
    assert not gateway.mock_calls


def test_only_admin_grant_and_test_or_schemii_managed_reads(service, profile):
    access = service.for_product("schemii")
    gateway = Mock()
    for operation in (*Op, "test_connection", None):
        if operation not in (
            Op.TEST_CONNECTION,
            Op.LIST_NAMESPACES,
            Op.INSPECT_CATALOG,
            Op.CONSOLE_READ,
            Op.BROWSE_ROWS,
            Op.CSV_EXPORT,
        ):
            with pytest.raises(ConnectionTargetForbiddenError):
                with access.use_operation("reader", profile.id, operation, gateway):
                    pytest.fail("unsupported product operation")
        else:
            with access.use_operation(
                "reader", profile.id, operation, gateway
            ) as target:
                assert isinstance(target, AuthorizedSnapshot)
                assert target.operation is operation
        if operation not in (Op.TEST_CONNECTION, Op.ASSIGN_ROLE):
            with pytest.raises(ConnectionTargetForbiddenError):
                service.check_managed_operation("admin", profile.id, operation)
    for product in ("schemoo", "schemer"):
        other = service.for_product(product)
        assert not other.list_snapshots("reader")
        for op in (Op.TEST_CONNECTION, Op.BROWSE_ROWS, Op.CONSOLE_READ, Op.CSV_EXPORT):
            with pytest.raises(ConnectionNotFoundError):
                other.check_operation("reader", profile.id, op)
    assert not gateway.mock_calls


def test_read_operations_are_disjoint_and_expire_at_context_exit(service, profile):
    access = service.for_product("schemii")
    gateway = Mock()
    guard = Mock()
    with access.use_operation(
        "reader", profile.id, Op.INSPECT_CATALOG, gateway
    ) as target:
        catalog = target.backend.inspect_catalog()
        with pytest.raises(ConnectionTargetForbiddenError):
            target.backend.query("SELECT 1", guard=guard)
    for operation in (Op.BROWSE_ROWS, Op.CONSOLE_READ, Op.CSV_EXPORT):
        with access.use_operation("reader", profile.id, operation, gateway) as target:
            backend = target.backend
            if operation is Op.BROWSE_ROWS:
                result, incomplete, _ = backend.browse(catalog, "items", guard=guard)
                assert result.rows == (("A",),) and not incomplete
            else:
                with pytest.raises(ConnectionTargetForbiddenError):
                    backend.browse(catalog, "items", guard=guard)
            if operation is Op.CONSOLE_READ:
                assert backend.query("SELECT 1", guard=guard).rows == ((1,),)
            else:
                with pytest.raises(ConnectionTargetForbiddenError):
                    backend.query("SELECT 1", guard=guard)
            with pytest.raises(ConnectionTargetForbiddenError):
                backend.inspect_catalog()
        if operation is Op.CONSOLE_READ:
            with pytest.raises(SnapshotReadError, match="binding changed"):
                backend.query("SELECT 1", guard=guard)
    assert guard.called and not gateway.mock_calls


def test_catalog_is_bound_to_one_schemii_operation_and_lifetime(service, profile):
    gateway = Mock()
    access = service.for_product("schemii")
    for operation in (Op.TEST_CONNECTION, Op.LIST_NAMESPACES):
        with access.use_operation("reader", profile.id, operation, gateway) as target:
            with pytest.raises(ConnectionTargetForbiddenError):
                target.backend.inspect_catalog()
    for product in ("schemoo", "schemer"):
        with pytest.raises(ConnectionNotFoundError):
            with service.for_product(product).use_operation(
                "reader", profile.id, Op.INSPECT_CATALOG, gateway
            ):
                pytest.fail("unexpected catalog access")
    with access.use_operation(
        "reader", profile.id, Op.INSPECT_CATALOG, gateway
    ) as target:
        assert isinstance(target, AuthorizedSnapshot)
        catalog = target.backend.inspect_catalog()
        assert catalog.identity == target.binding.identity
        assert [item.name for item in catalog.objects] == ["items"]
        for denied in (
            target.backend.validate_grant,
            target.backend.test_connection,
            target.backend.list_namespaces,
        ):
            with pytest.raises(ConnectionTargetForbiddenError):
                denied()
    with pytest.raises(SnapshotReadError, match="binding changed"):
        target.backend.inspect_catalog()
    assert not gateway.mock_calls


def test_offline_metadata_check_requires_the_exact_saved_grant(
    service, profile, auth, store, monkeypatch
):
    binding = service.for_product("schemii").check_operation(
        "reader", profile.id, Op.INSPECT_CATALOG
    )
    offline = _service(auth, store)
    access = offline.for_product("schemii")
    assert access.snapshot_workspace_inventory("reader") == (False, [], {binding})
    with pytest.raises(BackendUnavailableError):
        access.snapshot_workspace_profile("reader", profile.id)
    assert access.snapshot_workspace_profile(
        "reader", profile.id, expected=binding
    ) == (binding, profile.name)
    for different in (
        replace(binding, actor_id="stranger"),
        replace(binding, product="schemoo"),
        replace(binding, identity=replace(binding.identity, revision=2)),
        replace(
            binding,
            identity=replace(
                binding.identity,
                resource=TargetResource(
                    "sqlite",
                    (_KEY,),
                    2,
                ),
            ),
        ),
    ):
        with pytest.raises(TargetChangedError):
            access.snapshot_workspace_profile("reader", profile.id, expected=different)
    for product in ("schemoo", "schemer"):
        with pytest.raises(ConnectionNotFoundError):
            offline.for_product(product).snapshot_workspace_profile(
                "reader", profile.id, expected=binding
            )
    original = store.get_snapshot

    def revoke_during_lookup(identifier):
        result = original(identifier)
        _revoke(auth)
        return result

    monkeypatch.setattr(store, "get_snapshot", revoke_during_lookup)
    with pytest.raises(ConnectionNotFoundError):
        access.snapshot_workspace_profile("reader", profile.id, expected=binding)
    assert access.snapshot_workspace_inventory("reader") == (False, [], set())


@pytest.mark.parametrize("who", ["stranger", "reader", "disabled", "off", "missing"])
def test_every_admin_action_requires_live_provisioning_rights(
    auth, service, profile, who
):
    if who == "disabled":
        with auth.store.transaction(write=True) as state:
            state["users"]["admin"]["disabled"] = True
    elif who == "off":
        auth.enabled = False
    elif who == "missing":
        service.set_authority(None)
    actor = who if who in ("stranger", "reader") else "admin"
    for action in (
        lambda: service.list_managed_snapshots(actor),
        lambda: service.list_available_snapshots(actor),
        lambda: service.register_snapshot(actor, _KEY, 1),
        lambda: service.refresh_snapshots(actor),
        lambda: service.delete_snapshot(actor, profile.id, 1),
        lambda: service.check_managed_operation(actor, profile.id, Op.ASSIGN_ROLE),
    ):
        with pytest.raises(ConnectionTargetForbiddenError):
            action()
    with pytest.raises(ConnectionTargetForbiddenError):
        with service.use_managed_test(actor, profile.id, Mock()):
            pytest.fail("unexpected admin access")


@pytest.mark.parametrize(
    "change", ["separate", "off", "missing", "revoked", "disabled", "viewer", "owner"]
)
def test_grant_requires_live_account_and_whole_file_role(
    auth,
    service,
    profile,
    store,
    monkeypatch,
    change,
):
    if change == "off":
        auth.enabled = False
    elif change == "missing":
        service.set_authority(None)
    elif change == "revoked":
        _revoke(auth)
    else:
        with auth.store.transaction(write=True) as state:
            role = state["roles"]["readers"]
            if change == "separate":
                role["capabilities"].remove("schemii:access")
                state["roles"]["other"] = _role("other", "reader", "schemii:access")
            elif change == "disabled":
                state["users"]["reader"]["disabled"] = True
            elif change == "viewer":
                role["connections"][0]["allow_authoring"] = False
            else:
                role["connections"][0]["owner_id"] = "reader"
    access = service.for_product("schemii")
    assert not access.list_snapshots("reader")
    monkeypatch.setattr(
        service._snapshot_registry, "list_snapshots", Mock(side_effect=AssertionError)
    )
    if change in ("off", "missing"):
        with pytest.raises(ConnectionNotFoundError):
            access.snapshot_workspace_inventory("reader")
    else:
        assert access.snapshot_workspace_inventory("reader") == (True, [], set())
    service._snapshot_registry.list_snapshots.assert_not_called()
    monkeypatch.setattr(store, "resolve_snapshot", Mock(side_effect=AssertionError))
    with pytest.raises(ConnectionNotFoundError):
        access.check_operation("reader", profile.id, Op.TEST_CONNECTION)
    with pytest.raises(ConnectionNotFoundError):
        with access.use_operation("reader", profile.id, Op.TEST_CONNECTION, Mock()):
            pytest.fail("unauthorized snapshot")


def test_retained_binding_rejects_a_different_profile_actor_or_generation(
    service, profile
):
    access = service.for_product("schemii")
    binding = access.check_operation("reader", profile.id, Op.LIST_NAMESPACES)
    for different in (
        replace(binding, actor_id="someone"),
        replace(binding, product="admin"),
        replace(binding, identity=replace(binding.identity, revision=2)),
        replace(
            binding, identity=replace(binding.identity, profile_id="sqlite_" + "f" * 32)
        ),
        replace(
            binding,
            identity=replace(
                binding.identity,
                resource=TargetResource("sqlite", (_KEY,), 2),
            ),
        ),
    ):
        with pytest.raises(TargetChangedError):
            access.check_operation(
                "reader", profile.id, Op.TEST_CONNECTION, expected=different
            )
        with pytest.raises(TargetChangedError):
            with access.use_operation(
                "reader", profile.id, Op.TEST_CONNECTION, Mock(), expected=different
            ):
                pytest.fail("rebound a retained handle")


def test_file_changes_block_grants_and_delivery_but_leave_metadata_removable(
    root,
    tmp_path,
    auth,
    service,
    profile,
):
    access = service.for_product("schemii")
    binding = access.check_operation("reader", profile.id, Op.TEST_CONNECTION)
    with pytest.raises(SnapshotError):
        with access.use_operation(
            "reader", profile.id, Op.TEST_CONNECTION, Mock()
        ) as target:
            assert target.backend.test_connection().ok
            root.chmod(0o700)
            _database(root).rename(tmp_path / "retired")
            _publish(root, "B", generation=2)
            service.refresh_snapshots("admin")
    with pytest.raises(SnapshotError):
        service.check_managed_operation("admin", profile.id, Op.ASSIGN_ROLE)
    with pytest.raises(SnapshotError):
        access.check_operation(
            "reader", profile.id, Op.LIST_NAMESPACES, expected=binding
        )
    with pytest.raises(SnapshotError):
        service.register_snapshot("admin", _KEY, 1)
    assert service.list_managed_snapshots("admin") == [profile]
    with pytest.raises(ConnectionInUseError) as blocked:
        service.delete_snapshot("admin", profile.id, 1)
    assert blocked.value.dependencies == {"account_roles": 1}
    _revoke(auth)
    with pytest.raises(ConnectionConflictError) as conflict:
        service.delete_snapshot("admin", profile.id, 2)
    assert conflict.value.current_revision == 1
    current = _database(root, 2)
    before = current.read_bytes()
    service.delete_snapshot("admin", profile.id, 1)
    assert current.read_bytes() == before
    assert service.register_snapshot("admin", _KEY, 2).id != profile.id


def test_durable_digest_stops_generation_reuse_after_restart(
    auth, store, profile, tmp_path
):
    other = tmp_path / "another"
    other.mkdir()
    _publish(other, "B")
    restarted = _service(auth, store, SnapshotRegistry(other))
    access = restarted.for_product("schemii")
    for action in (
        lambda: restarted.check_managed_operation("admin", profile.id, Op.ASSIGN_ROLE),
        lambda: access.check_operation("reader", profile.id, Op.LIST_NAMESPACES),
    ):
        with pytest.raises(SnapshotError) as error:
            action()
        assert error.value.code == "snapshot_stale"
    with pytest.raises(SnapshotError):
        with restarted.use_managed_test("admin", profile.id, Mock()):
            pytest.fail("substituted another dataset")


@pytest.mark.parametrize("change", ["revoked", "admin", "digest", "revision"])
def test_recheck_after_metadata_resolution_withholds_changed_access(
    service,
    store,
    profile,
    auth,
    change,
    monkeypatch,
):
    resolve = store.resolve_snapshot
    calls = 0

    def changed(connection_id):
        nonlocal calls
        saved = resolve(connection_id)
        calls += 1
        if change == "revoked":
            _revoke(auth)
        elif change == "admin":
            with auth.store.transaction(write=True) as state:
                state["roles"]["admins"]["user_ids"] = []
        elif calls > 1:
            update = {"sha256": "0" * 64} if change == "digest" else {"revision": 2}
            return saved.model_copy(update=update)
        return saved

    monkeypatch.setattr(store, "resolve_snapshot", changed)
    bind = Mock(side_effect=AssertionError)
    monkeypatch.setattr(service.backends, "resolve", bind)
    if change == "admin":
        context = service.use_managed_test("admin", profile.id, Mock())
        error = ConnectionTargetForbiddenError
    else:
        context = service.for_product("schemii").use_operation(
            "reader", profile.id, Op.TEST_CONNECTION, Mock()
        )
        error = ConnectionNotFoundError if change == "revoked" else TargetChangedError
    with pytest.raises(error):
        with context:
            pytest.fail("bound after replacement or revocation")
    bind.assert_not_called()


def test_grant_revoked_after_discovery_withholds_delivery(service, auth, profile):
    access = service.for_product("schemii")
    with pytest.raises(ConnectionNotFoundError):
        with access.use_operation(
            "reader", profile.id, Op.LIST_NAMESPACES, Mock()
        ) as selected:
            assert selected.backend.list_namespaces()
            _revoke(auth)


@pytest.mark.parametrize("when", ["admission", "delivery"])
def test_snapshot_discovery_honors_additional_operation_check(service, profile, when):
    access = service.for_product("schemii")
    allowed = when == "delivery"

    def check_access():
        if not allowed:
            raise ConnectionNotFoundError("Access changed")

    with pytest.raises(ConnectionNotFoundError, match="Access changed"):
        with access.use_operation(
            "reader", profile.id, Op.LIST_NAMESPACES, Mock(), check_access=check_access
        ) as selected:
            assert allowed
            assert selected.backend.list_namespaces()
            allowed = False


def test_reader_rechecks_before_using_a_newly_opened_handle(
    service,
    auth,
    profile,
    monkeypatch,
):
    registry = service._snapshot_registry
    original = registry.open_readonly

    @contextmanager
    def revoke_on_open(*args, **kwargs):
        with original(*args, **kwargs) as connection:
            _revoke(auth)
            yield connection

    monkeypatch.setattr(registry, "open_readonly", revoke_on_open)
    access = service.for_product("schemii")
    with pytest.raises(SnapshotReadError) as error:
        with access.use_operation(
            "reader", profile.id, Op.TEST_CONNECTION, Mock()
        ) as selected:
            selected.backend.test_connection()
    assert error.value.code == "snapshot_denied"


@pytest.mark.parametrize(
    "changes",
    [
        {"owner_id": "reader"},
        {"ownership": "user"},
        {"mode": "read_write"},
        {"generation": True},
        {"revision": 0},
        {"backend": "postgresql"},
        {"profile_version": True},
    ],
)
def test_corrupt_snapshot_identity_fails_closed(
    service,
    store,
    profile,
    monkeypatch,
    changes,
):
    resolved = store.resolve_snapshot(profile.id).model_copy(update=changes)
    monkeypatch.setattr(store, "resolve_snapshot", lambda _: resolved)
    with pytest.raises(BackendUnavailableError):
        service.check_managed_operation("admin", profile.id, Op.ASSIGN_ROLE)
    with pytest.raises(BackendUnavailableError):
        service.for_product("schemii").check_operation(
            "reader", profile.id, Op.TEST_CONNECTION
        )


def test_grants_require_an_available_read_transaction(root, auth, store):
    _publish(root)
    path = _database(root)
    path.chmod(0o600)
    with closing(sqlite3.connect(path, timeout=0)) as writer:
        path.chmod(0o440)
        service = _service(auth, store, SnapshotRegistry(root))
        saved = service.register_snapshot("admin", _KEY, 1)
        writer.execute("BEGIN EXCLUSIVE")
        with pytest.raises(SnapshotReadError) as error:
            service.check_managed_operation("admin", saved.id, Op.ASSIGN_ROLE)
        assert error.value.code == "snapshot_busy"
        writer.rollback()
    grant = service.check_managed_operation("admin", saved.id, Op.ASSIGN_ROLE)
    assert grant.identity == service.target_identity(saved)


def test_admin_deletion_serializes_with_grant_validation_and_write(
    service, auth, monkeypatch
):
    saved = service.register_snapshot("admin", _KEY, 1)
    attempted = Event()
    original = service.snapshot_grant_guard

    def entering_guard(**options):
        attempted.set()
        return original(**options)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with service.snapshot_grant_guard():
            service.check_managed_operation("admin", saved.id, Op.ASSIGN_ROLE)
            monkeypatch.setattr(service, "snapshot_grant_guard", entering_guard)
            deletion = pool.submit(service.delete_snapshot, "admin", saved.id, 1)
            assert attempted.wait(2)
            assert not deletion.done()
            _grant(auth, saved)
        with pytest.raises(ConnectionInUseError):
            deletion.result(timeout=2)
    assert service.list_managed_snapshots("admin") == [saved]


def test_active_test_keeps_the_profile_until_delivery(service, monkeypatch):
    saved = service.register_snapshot("admin", _KEY, 1)
    attempted = Event()
    original = service._lock_for

    def lock_for(owner_id, connection_id):
        assert (owner_id, connection_id) == (POOL, saved.id)
        attempted.set()
        return original(owner_id, connection_id)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with service.use_managed_test("admin", saved.id, Mock()) as selected:
            monkeypatch.setattr(service, "_lock_for", lock_for)
            deletion = pool.submit(service.delete_snapshot, "admin", saved.id, 1)
            assert attempted.wait(2)
            assert not deletion.done()
            assert selected.backend.test_connection().ok
        deletion.result(timeout=2)
    assert not service.list_managed_snapshots("admin")


@pytest.mark.parametrize("code", ["snapshot_cancelled", "snapshot_timeout"])
def test_late_dependency_check_cannot_delete_a_snapshot(service, monkeypatch, code):
    saved = service.register_snapshot("admin", _KEY, 1)
    require_unused = service._require_unused
    now = monotonic()
    deadline = now + 1
    token = ReadCancellation()

    def delayed(*args):
        nonlocal now
        require_unused(*args)
        if code == "snapshot_cancelled":
            token.cancel()
        else:
            now = deadline

    with monkeypatch.context() as patch:
        patch.setattr(reader, "monotonic", lambda: now)
        patch.setattr(service, "_require_unused", delayed)
        with pytest.raises(SnapshotReadError) as error:
            service.delete_snapshot(
                "admin", saved.id, 1, deadline=deadline, cancel=token
            )
        assert error.value.code == code
    assert service.list_managed_snapshots("admin") == [saved]
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(service.delete_snapshot, "admin", saved.id, 1).result(timeout=2)
    assert not service.list_managed_snapshots("admin")


@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize(
    "change", ["snapshot_cancelled", "snapshot_timeout", "demoted", "disabled"]
)
def test_snapshot_writer_rechecks_after_repository_lock(
    service, store, auth, monkeypatch, delete, change
):
    saved = service.register_snapshot("admin", _KEY, 1)
    token = ReadCancellation()
    now = monotonic()
    deadline = now + 2
    waiting = Event()
    lock = store._lock

    class ObservedLock:
        def __enter__(self):
            waiting.set()
            return lock.__enter__()

        def __exit__(self, *args):
            return lock.__exit__(*args)

    def write(**options):
        if delete:
            return service.delete_snapshot("admin", saved.id, 1, **options)
        return service.register_snapshot("admin", _KEY, 1, **options)

    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
        patch.setattr(reader, "monotonic", lambda: now)
        # Finish the preliminary read so only the final writer has to wait.
        patch.setattr(store, "get_snapshot", Mock(return_value=saved))
        patch.setattr(store, "_lock", ObservedLock())
        with lock:
            job = pool.submit(write, deadline=deadline, cancel=token)
            assert waiting.wait(2)
            if change == "snapshot_cancelled":
                token.cancel()
            elif change == "snapshot_timeout":
                now = deadline
            else:
                with auth.store.transaction(write=True) as state:
                    if change == "demoted":
                        state["roles"]["admins"]["user_ids"].clear()
                    else:
                        state["users"]["admin"]["disabled"] = True
        if change in ("demoted", "disabled"):
            with pytest.raises(ConnectionTargetForbiddenError) as denied:
                job.result(timeout=2)
            assert denied.value.code == "target_operation_forbidden"
            with auth.store.transaction(write=True) as state:
                state["roles"]["admins"]["user_ids"] = ["admin"]
                state["users"]["admin"]["disabled"] = False
        else:
            with pytest.raises(SnapshotReadError) as error:
                job.result(timeout=2)
            assert error.value.code == change
    assert service.list_managed_snapshots("admin") == [saved]
    assert not reader._actors and not reader._resources
    write()
    assert len(service.list_managed_snapshots("admin")) == (0 if delete else 2)


def _probe(service, profile, **options):
    with service.for_product("schemii").use_operation(
        "reader", profile.id, Op.TEST_CONNECTION, Mock(), **options
    ) as selected:
        return selected.backend.test_connection()


def test_held_profile_lock_rejects_discovery_before_storage(
    service, profile, monkeypatch
):
    registry = service._snapshot_registry
    fingerprint = Mock(wraps=registry.fingerprint)
    monkeypatch.setattr(registry, "fingerprint", fingerprint)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with service._lock_for(POOL, profile.id):
            job = pool.submit(_probe, service, profile)
            with pytest.raises(SnapshotReadError) as error:
                job.result(timeout=2)
            assert error.value.code == "snapshot_busy"
            fingerprint.assert_not_called()
        assert pool.submit(_probe, service, profile).result(timeout=2).ok
    assert not reader._actors and not reader._resources


def test_quota_precedes_every_full_file_check(service, profile, monkeypatch):
    registry = service._snapshot_registry
    with monkeypatch.context() as patch:
        for name in ("validate", "fingerprint", "open_readonly"):
            patch.setattr(registry, name, Mock(side_effect=AssertionError))
        patch.setattr(reader, "_GLOBAL_LIMIT", 0)
        for action in (
            lambda: _probe(service, profile),
            lambda: service.check_managed_operation(
                "admin", profile.id, Op.ASSIGN_ROLE
            ),
            lambda: service.register_snapshot("admin", _KEY, 1),
            lambda: service.for_product("schemii").check_operation(
                "reader", profile.id, Op.LIST_NAMESPACES
            ),
        ):
            with pytest.raises(SnapshotReadError) as error:
                action()
            assert error.value.code == "snapshot_busy"
    assert not reader._actors and not reader._resources
    assert _probe(service, profile).ok


@pytest.mark.parametrize("code", ["snapshot_timeout", "snapshot_cancelled"])
def test_blocked_registry_observes_the_worker_budget(
    service, profile, monkeypatch, code
):
    registry = service._snapshot_registry
    entered = Event()
    fingerprint = registry.fingerprint
    token = ReadCancellation()

    def checking(*args, **kwargs):
        entered.set()
        return fingerprint(*args, **kwargs)

    monkeypatch.setattr(registry, "fingerprint", checking)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with registry._lock:
            deadline = monotonic() + 0.5 if code == "snapshot_timeout" else None
            job = pool.submit(_probe, service, profile, deadline=deadline, cancel=token)
            assert entered.wait(2)
            if code == "snapshot_cancelled":
                token.cancel()
            with pytest.raises(SnapshotReadError) as error:
                job.result(timeout=2)
            assert error.value.code == code
            assert not reader._actors and not reader._resources
        assert pool.submit(_probe, service, profile).result(timeout=2).ok


def test_registration_reuses_one_budget_and_never_publishes_late_metadata(
    service,
    monkeypatch,
):
    registry = service._snapshot_registry
    validate = registry.validate
    fingerprint = registry.fingerprint
    now = monotonic()
    deadline = now + 2
    calls = []

    def inspect(*args, **kwargs):
        nonlocal now
        calls.append(kwargs["deadline"])
        assert reader._actors == {"admin": 1}
        info = validate(*args, **kwargs)
        now += 1
        return info

    def delayed(*args, **kwargs):
        nonlocal now
        calls.append(kwargs["deadline"])
        assert reader._resources == {_KEY: 1}
        digest = fingerprint(*args, **kwargs)
        now = deadline
        return digest

    monkeypatch.setattr(reader, "monotonic", lambda: now)
    monkeypatch.setattr(registry, "validate", inspect)
    monkeypatch.setattr(registry, "fingerprint", delayed)
    with pytest.raises(SnapshotReadError) as error:
        service.register_snapshot("admin", _KEY, 1, deadline=deadline)
    assert error.value.code == "snapshot_timeout"
    assert calls == [deadline, deadline]
    assert not service.list_managed_snapshots("admin")
    assert not reader._actors and not reader._resources


def test_one_deadline_from_profile_lock_to_final_digest(service, profile, monkeypatch):
    started = now = monotonic()
    registry = service._snapshot_registry
    original_lock = service._lock_for
    calls = []

    def delayed_lock(*args):
        nonlocal now
        now += 1
        return original_lock(*args)

    def observed(name, method):
        def call(*args, **kwargs):
            calls.append((name, kwargs["deadline"]))
            assert reader._actors == {"reader": 1} and reader._resources == {_KEY: 1}
            kwargs["check"]()
            return method(*args, **kwargs)

        return call

    monkeypatch.setattr(reader, "monotonic", lambda: now)
    monkeypatch.setattr(service, "_lock_for", delayed_lock)
    for name in ("fingerprint", "open_readonly"):
        monkeypatch.setattr(registry, name, observed(name, getattr(registry, name)))
    assert _probe(service, profile).ok
    assert calls[0][0] == calls[-1][0] == "fingerprint"
    assert any(name == "open_readonly" for name, _ in calls)
    assert {deadline for _, deadline in calls} == {started + reader._LIFETIME_SECONDS}
    assert not reader._actors and not reader._resources


@pytest.mark.parametrize(
    "stage", ["initial", "retained", "reader", "delivery", "grant"]
)
@pytest.mark.parametrize("code", ["snapshot_cancelled", "snapshot_timeout"])
def test_budget_expiry_and_cancellation_withhold_service_results(
    service,
    profile,
    auth,
    monkeypatch,
    stage,
    code,
):
    access = service.for_product("schemii")
    binding = access.check_operation("reader", profile.id, Op.TEST_CONNECTION)
    token = ReadCancellation()
    now = monotonic()
    deadline = now + 2
    options = dict(expected=binding, cancel=token, deadline=deadline)

    def stop():
        nonlocal now
        if code == "snapshot_cancelled":
            token.cancel()
        else:
            now = deadline

    with monkeypatch.context() as patch, pytest.raises(SnapshotReadError) as error:
        patch.setattr(reader, "monotonic", lambda: now)
        if stage == "initial":
            stop()
        if stage == "retained":
            stop()
            access.check_operation("reader", profile.id, Op.TEST_CONNECTION, **options)
            pytest.fail("delivered stale metadata")
        with access.use_operation(
            "reader", profile.id, Op.TEST_CONNECTION, Mock(), **options
        ) as selected:
            if stage == "reader":
                stop()
            assert selected.backend.test_connection().ok
            if stage == "delivery":
                stop()
            if stage == "grant":
                original = auth.connection_access

                def late_grant(*args):
                    result = original(*args)
                    stop()
                    return result

                patch.setattr(auth, "connection_access", late_grant)
    assert error.value.code == code
    assert not reader._actors and not reader._resources
    assert _probe(service, profile).ok
