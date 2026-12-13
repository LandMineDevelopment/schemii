"""Use-time checks at the shared operation boundary and its HTTP callers."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from schemii.common.auth.middleware import default_trusted_origins
from schemii.common.auth.service import COOKIE, password_hash
from schemii.common.backends import (
    BackendRegistry,
    BackendUnavailableError,
    TargetResource,
)
from schemii.common.connections.models import (
    SCHEMII_CONNECTION_OWNER_ID,
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
    ResolvedPostgresConnection,
)
from schemii.common.connections.operations import TargetChangedError, TargetOperation
from schemii.common.connections.policy import (
    ConnectionTargetForbiddenError,
    InternalOnlyConnectionTargetPolicy,
    MetadataControlPlaneTargetPolicy,
)
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import (
    ConnectionNotFoundError,
    InMemoryConnectionRepository,
)
from schemii.common.postgres.adapter import PostgresAdapter
from tests.test_api import client as api_client, create_connection
from tests.test_schemii_managed_background_connections import _application, _revoke
from tests.test_schemii_managed_connections_api import client as client

pytest_plugins = ["inspection_fixtures"]

_REQUEST = PostgresConnectionCreate(
    name="Analysis",
    host="source",
    database="sales",
    username="reader",
    password="private-sentinel",
)


@pytest.mark.parametrize(
    "tag",
    [
        {"backend": "sqlite"},
        {"backend": "unregistered"},
        {"backend": []},
        *[{"profile_version": v} for v in (True, 1.0, "1", None, 2)],
    ],
)
def test_registry_checks_tag_version_and_exact_types(tag):
    connections = ConnectionService(InMemoryConnectionRepository(), ())
    registry = connections.backends
    profile = connections.create("owner", _REQUEST)
    with connections.use("owner", profile.id) as target:
        with pytest.raises(BackendUnavailableError):
            registry.for_profile(profile.model_copy(update=tag))
        with pytest.raises(BackendUnavailableError):
            registry.resolve(target.model_copy(update=tag), Mock())
        with pytest.raises(BackendUnavailableError):
            registry.for_profile(target)
        with pytest.raises(BackendUnavailableError):
            registry.resolve(profile, Mock())


@pytest.mark.parametrize(
    "change", ["backend", "type", "version", "owner", "role", "resource"]
)
def test_legacy_and_explicit_use_reject_a_substituted_resolved_target(
    monkeypatch, change
):
    class OtherTarget(ResolvedPostgresConnection):
        pass

    store = InMemoryConnectionRepository()
    connections = ConnectionService(store, ())
    access = connections.for_product("schemii")
    profile = connections.create("owner", _REQUEST)
    target = store.resolve("owner", profile.id)
    bad = {
        "backend": target.model_copy(update={"backend": "sqlite"}),
        "type": OtherTarget.model_validate(target.model_dump()),
        "version": target.model_copy(update={"profile_version": True}),
        "owner": target.model_copy(update={"owner_id": "another"}),
        "role": target.model_copy(update={"username": "writer"}),
        "resource": target.model_copy(update={"database": "other"}),
    }[change]
    monkeypatch.setattr(store, "resolve", lambda *_: bad)
    gateway = Mock()
    for use in (
        access.use("owner", profile.id),
        access.use_operation(
            "owner", profile.id, TargetOperation.TEST_CONNECTION, gateway
        ),
    ):
        with pytest.raises((BackendUnavailableError, ConnectionNotFoundError)):
            with use:
                pytest.fail("accepted a different target")
    assert not gateway.mock_calls


@pytest.mark.parametrize("operation", [None, "test_connection", [], "unknown"])
def test_unknown_operations_do_not_resolve_a_credential(monkeypatch, operation):
    store = InMemoryConnectionRepository()
    connections = ConnectionService(store, ())
    profile = connections.create("owner", _REQUEST)
    resolve = Mock(side_effect=AssertionError)
    monkeypatch.setattr(store, "resolve", resolve)
    with pytest.raises(ConnectionTargetForbiddenError) as caught:
        with connections.for_product("schemii").use_operation(
            "owner", profile.id, operation, Mock()
        ):
            pytest.fail("unknown operation")
    assert caught.value.code == "target_operation_unsupported"
    resolve.assert_not_called()


def test_check_is_metadata_only_and_binds_every_scope_before_use(monkeypatch):
    store = InMemoryConnectionRepository()
    connections = ConnectionService(store, ())
    access = connections.for_product("schemii")
    profile = connections.create("owner", _REQUEST)
    resolve = Mock(wraps=store.resolve)
    monkeypatch.setattr(store, "resolve", resolve)
    operation = TargetOperation.INSPECT_CATALOG
    expected = access.check_operation("owner", profile.id, operation)
    assert expected.identity == connections.target_identity(profile)
    assert expected.identity.resource.generation is None
    assert "private-sentinel" not in repr(expected)
    for change in (
        replace(expected, product="schemer"),
        replace(expected, actor_id="other"),
        *[
            replace(expected, identity=replace(expected.identity, **update))
            for update in (
                {"owner_id": "other"},
                {"profile_id": "different"},
                {"role": "other"},
                {"revision": 2},
                {"resource": TargetResource("other", expected.identity.resource.parts)},
            )
        ],
    ):
        with pytest.raises(TargetChangedError):
            with access.use_operation(
                "owner", profile.id, operation, Mock(), expected=change
            ):
                pytest.fail("changed evidence")
    resolve.assert_not_called()
    with access.use_operation(
        "owner",
        profile.id,
        TargetOperation.BROWSE_ROWS,
        Mock(),
        expected=expected,
    ) as target:
        assert target.binding == expected
        assert target.backend.identity == expected.identity
        assert target.connection.id == profile.id
        assert "private-sentinel" not in repr(target)
    resolve.assert_called_once()
    connections.update(
        "owner",
        profile.id,
        PostgresConnectionUpdate(expected_revision=1, name="Changed"),
    )
    with pytest.raises(TargetChangedError):
        access.check_operation("owner", profile.id, operation, expected=expected)


def test_same_schema_cannot_substitute_data_between_inspection_and_read():
    # Fake versioned resources on the existing test adapter. No file driver.
    datasets = {
        ("first", 1): {"columns": ("id",), "rows": [(1,)]},
        ("first", 2): {"columns": ("id",), "rows": [(2,)]},
        ("second", 1): {"columns": ("id",), "rows": [(3,)]},
    }
    current = ("first", 1)

    class VersionedAdapter(PostgresAdapter):
        @staticmethod
        def identity_for(profile):
            name, generation = current
            return replace(
                PostgresAdapter.identity_for(profile),
                resource=TargetResource("postgresql", (name,), generation),
            )

    connections = ConnectionService(InMemoryConnectionRepository(), ())
    connections.backends = BackendRegistry({"postgresql": VersionedAdapter})
    profile = connections.create("owner", _REQUEST)
    access = connections.for_product("schemii")
    gateway = Mock()
    gateway.introspect.side_effect = lambda *_: datasets[current]["columns"]
    gateway.execute_console.side_effect = lambda *a, **kw: datasets[current]["rows"]
    with access.use_operation(
        "owner", profile.id, TargetOperation.INSPECT_CATALOG, gateway
    ) as target:
        inspected = target.binding
        columns = target.backend.introspect("public")

    def read(expected):
        with access.use_operation(
            "owner",
            profile.id,
            TargetOperation.CONSOLE_READ,
            gateway,
            expected=expected,
        ) as selected:
            return selected.backend.execute_read(
                "public", ["SELECT id"], on_started=lambda _: True
            )

    assert read(inspected) == [(1,)]
    for current in (("first", 2), ("second", 1)):
        assert columns == datasets[current]["columns"]
        with pytest.raises(TargetChangedError):
            read(inspected)
        fresh = access.check_operation(
            "owner", profile.id, TargetOperation.INSPECT_CATALOG
        )
        assert read(fresh) == datasets[current]["rows"]
    assert gateway.execute_console.call_count == 3


def test_managed_catalog_needs_readable_columns_and_same_role():
    app, auth, profile, _, gateway = _application()
    access = app.state.services.connections.for_product("schemoo")
    with auth.store.transaction(write=True) as state:
        state["roles"]["separate"] = dict(
            id="separate",
            user_ids=["reader"],
            capabilities=["schemoo:access"],
            connections=[],
            dashboards=[],
        )
    with pytest.raises(ConnectionNotFoundError):
        access.check_operation("reader", profile.id, TargetOperation.INSPECT_READABLE)
    with auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["capabilities"].append("schemoo:access")
    binding = access.check_operation(
        "reader", profile.id, TargetOperation.INSPECT_READABLE
    )
    assert binding.identity.owner_id == SCHEMII_CONNECTION_OWNER_ID
    for operation in (
        TargetOperation.INSPECT_CATALOG,
        TargetOperation.RAW_SESSION,
        TargetOperation.MIGRATION_APPLY,
        TargetOperation.AI_WRITE,
        TargetOperation.REPORT_EXPORT,
        TargetOperation.ASSIGN_ROLE,
    ):
        with pytest.raises(ConnectionTargetForbiddenError) as caught:
            with access.use_operation(
                "reader", profile.id, operation, gateway, expected=binding
            ):
                pytest.fail("unavailable product operation")
        assert caught.value.code == "target_operation_forbidden"
    assert not gateway.resolved_owners


def test_checked_operation_rechecks_report_scope_and_rejects_product_mismatch():
    connections = ConnectionService(InMemoryConnectionRepository(), ())
    profile = connections.create_schemii_owned(_REQUEST)
    operation = TargetOperation.REPORT_READ
    gateway = Mock()
    checked = []

    def check():
        checked.append(operation)
        return connections.check_profile_operation(
            "viewer", "schemer", connections.get_schemii_owned(profile.id), operation
        )

    with connections.use_checked_operation(check, operation, gateway) as target:
        assert checked == [operation, operation]
        assert target.binding.actor_id == "viewer"
        assert target.connection.owner_id == SCHEMII_CONNECTION_OWNER_ID
    with pytest.raises(ConnectionTargetForbiddenError):
        with connections.use_checked_operation(
            check, TargetOperation.RAW_SESSION, gateway
        ):
            pytest.fail("used a report binding for a console session")
    assert not gateway.mock_calls


@pytest.mark.parametrize("method", ["get", "resolve"])
def test_managed_owner_must_be_explicit_on_both_profile_shapes(monkeypatch, method):
    app, _, profile, _, gateway = _application()
    store = app.state.services.metadata.connections
    read = getattr(store, method)

    def ownerless(*args):
        return read(*args).model_copy(update={"owner_id": None})

    monkeypatch.setattr(store, method, ownerless)
    access = app.state.services.connections.for_product("schemii")
    with pytest.raises(ConnectionNotFoundError):
        with access.use_operation(
            "reader", profile.id, TargetOperation.INSPECT_CATALOG, gateway
        ):
            pytest.fail("accepted an ownerless pool login")


@pytest.mark.parametrize("change", ["revoked", "disabled", "revision"])
def test_recheck_after_credential_resolution_rejects_changed_authority(
    monkeypatch, change
):
    app, auth, profile, _, gateway = _application()
    connections = app.state.services.connections
    access = connections.for_product("schemii")
    store = app.state.services.metadata.connections
    resolve = store.resolve

    def changed(*args):
        target = resolve(*args)
        if change == "revision":
            connections.update_schemii_owned(
                profile.id, PostgresConnectionUpdate(expected_revision=1, name="new")
            )
        elif change == "disabled":
            with auth.store.transaction(write=True) as state:
                state["users"]["reader"]["disabled"] = True
        else:
            _revoke(auth)
        return target

    monkeypatch.setattr(store, "resolve", changed)
    bind = Mock(side_effect=AssertionError)
    monkeypatch.setattr(connections.backends, "resolve", bind)
    error = TargetChangedError if change == "revision" else ConnectionNotFoundError
    with pytest.raises(error):
        with access.use_operation(
            "reader", profile.id, TargetOperation.INSPECT_CATALOG, gateway
        ):
            pytest.fail("stale operation")
    bind.assert_not_called()


@pytest.mark.parametrize(
    "policy",
    [
        InternalOnlyConnectionTargetPolicy.from_hosts(("approved",)),
        MetadataControlPlaneTargetPolicy.from_dsn(
            f"host=source port={_REQUEST.port} dbname=metadata"
        ),
    ],
)
def test_rechecks_enforce_host_and_metadata_exclusion(policy):
    store = InMemoryConnectionRepository()
    profile = store.create("owner", _REQUEST)
    access = ConnectionService(store, (), target_policy=policy).for_product("schemii")
    with pytest.raises(ConnectionTargetForbiddenError):
        access.check_operation("owner", profile.id, TargetOperation.TEST_CONNECTION)
    with pytest.raises(ConnectionTargetForbiddenError):
        with access.use_operation(
            "owner", profile.id, TargetOperation.TEST_CONNECTION, Mock()
        ):
            pytest.fail("target denied by deployment policy")


def test_real_discovery_routes_gate_each_operation_independently(monkeypatch):
    api, gateway = api_client()
    profile = create_connection(api)
    root = f"/api/v1/connections/{profile['id']}"
    all_ops = PostgresAdapter.operations
    for disabled in (TargetOperation.TEST_CONNECTION, TargetOperation.LIST_NAMESPACES):
        monkeypatch.setattr(PostgresAdapter, "operations", all_ops - {disabled})
        responses = {
            TargetOperation.TEST_CONNECTION: api.post(root + "/test"),
            TargetOperation.LIST_NAMESPACES: api.get(root + "/namespaces"),
        }
        denied = responses.pop(disabled)
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "target_operation_unsupported"
        assert "database secret" not in denied.text
        assert next(iter(responses.values())).status_code == 200
    assert len(gateway.connections) == 2


def test_namespace_delivery_rechecks_a_grant_revoked_during_discovery():
    app, auth, profile, _, gateway = _application()
    with auth.store.transaction(write=True) as state:
        state["users"]["reader"]["password_hash"] = password_hash("fixture-password")
    origin = default_trusted_origins().partition(",")[0]
    api = TestClient(app, base_url=origin, headers={"Origin": origin})
    api.cookies.set(COOKIE, auth.login("reader", "fixture-password")[0])

    def namespaces(target):
        _revoke(auth)
        return (SimpleNamespace(name="withheld", system=False),)

    gateway.list_namespaces = Mock(side_effect=namespaces)
    response = api.get(f"/api/v1/connections/{profile.id}/namespaces")
    gateway.list_namespaces.assert_called_once()
    assert response.status_code == 404
    assert "withheld" not in response.text


def test_admin_access_is_rechecked_before_testing_the_resolved_login(
    client, monkeypatch
):
    api, app, tested = client
    connections = app.state.services.connections
    managed = connections.create_schemii_owned(_REQUEST)
    store = connections._repository
    resolve = store.resolve

    def revoke(*args):
        target = resolve(*args)
        monkeypatch.setattr(app.state.auth, "is_admin", lambda _: False)
        return target

    monkeypatch.setattr(store, "resolve", revoke)
    response = api.post(f"/api/v1/admin/schemii-connections/{managed.id}/test")
    assert response.status_code == 403
    assert not tested


def test_admin_testing_and_grants_use_the_registry_and_keep_private_profiles_hidden(
    client,
    monkeypatch,
):
    api, app, tested = client
    connections = app.state.services.connections
    managed = connections.create_schemii_owned(_REQUEST)
    private = connections.create("owner", _REQUEST)
    endpoint = "/api/v1/admin/schemii-connections"
    original_roles = api.get("/api/v1/admin/roles").json()
    role = dict(
        name="Readers",
        capabilities=["schemii:access"],
        connections=[
            dict(
                connection_id=managed.id,
                owner_id=managed.owner_id,
                allow_authoring=True,
            )
        ],
    )
    with monkeypatch.context() as patch:
        patch.setattr(connections, "backends", BackendRegistry({}))
        assert api.post(f"{endpoint}/{private.id}/test").status_code == 404
        for response in (
            api.post(f"{endpoint}/{managed.id}/test"),
            api.post("/api/v1/admin/roles", json=role),
        ):
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "target_backend_unavailable"
            assert "private-sentinel" not in response.text
    monkeypatch.setattr(
        PostgresAdapter,
        "operations",
        PostgresAdapter.operations
        - {
            TargetOperation.TEST_CONNECTION,
            TargetOperation.ASSIGN_ROLE,
        },
    )
    assert api.post(f"{endpoint}/{managed.id}/test").status_code == 403
    assert api.post("/api/v1/admin/roles", json=role).status_code == 403
    assert not tested
    assert api.get("/api/v1/admin/roles").json() == original_roles


def test_dashboard_assignment_compares_the_exact_resource_without_opening_it(
    client,
    monkeypatch,
):
    api, app, tested = client
    services = app.state.services
    managed = services.connections.create_schemii_owned(_REQUEST)
    source = services.connections.create(
        "author", _REQUEST.model_copy(update={"username": "author"})
    )
    services.dashboards = SimpleNamespace(
        get=lambda *_: SimpleNamespace(model_id="model")
    )
    services.models = SimpleNamespace(
        get=lambda *_: SimpleNamespace(
            connection_id=source.id,
            connection_owner_id=source.owner_id,
        )
    )
    role = dict(
        name="Viewers",
        capabilities=["schemer:access"],
        connections=[dict(owner_id=managed.owner_id, connection_id=managed.id)],
        dashboards=[
            dict(
                owner_id="author",
                dashboard_id="dashboard",
                connection_owner_id=managed.owner_id,
                connection_id=managed.id,
            )
        ],
    )
    identity = PostgresAdapter.identity_for
    generations = {source.id: 1, managed.id: 2}

    def versioned(profile):
        value = identity(profile)
        return replace(
            value, resource=replace(value.resource, generation=generations[profile.id])
        )

    monkeypatch.setattr(PostgresAdapter, "identity_for", staticmethod(versioned))
    assert api.post("/api/v1/admin/roles", json=role).status_code == 422
    generations[managed.id] = 1
    assert api.post("/api/v1/admin/roles", json=role).status_code == 201
    assert not tested


def test_discovery_journeys_reach_the_installed_database_operations(
    inspection_baseline,
):
    documents = inspection_baseline.documents
    routes = {route["id"]: route for route in documents["system"]["routes"]}
    operations = {
        op["name"]: op["implementationObjectId"]
        for op in documents["database"]["operations"]
    }
    for route_id, operation in (
        (
            "post:/api/v1/admin/schemii-connections/{connection_id}/test",
            "test_connection",
        ),
        ("post:/api/v1/connections/{connection_id}/test", "test_connection"),
        ("get:/api/v1/connections/{connection_id}/namespaces", "list_namespaces"),
    ):
        journey = routes[route_id]["journey"]
        assert journey["status"] == "complete"
        assert any(
            node["objectId"] == operations[operation]
            and node["evidence"]["kind"] == "installed-postgres-gateway"
            for node in journey["nodes"]
        )
