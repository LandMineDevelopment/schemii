"""Target contracts and the two authorized connection discovery routes."""

from datetime import date
from decimal import Decimal
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from schemii.common.auth.middleware import default_trusted_origins
from schemii.common.auth.service import COOKIE, password_hash
from schemii.common.backends import (
    BackendRegistry,
    BackendUnavailableError,
    TargetResource,
)
from schemii.common.connections.models import (
    SCHEMII_CONNECTION_OWNER_ID,
    ResolvedPostgresConnection,
)
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import InMemoryConnectionRepository
from schemii.common.postgres import (
    PostgresCatalogLimitError,
    PostgresCatalogLimits,
    PostgresConnectionCapacityError,
    PostgresConnectionError,
    PostgresConsoleCancelledError,
    PostgresConsoleLimitError,
    PostgresDatabaseMismatchError,
    PostgresDriverUnavailableError,
    PostgresQueryError,
    PsycopgPostgresGateway,
)
from schemii.common.postgres.console import gateway as console
from tests.test_api import client, create_connection
from tests.test_postgres_gateway import (
    FakeConnectFactory,
    catalog_responses,
    metadata_responses,
    resolved_connection,
)
from tests.test_schemii_managed_background_connections import _application, _revoke


@pytest.fixture
def registry():
    return ConnectionService(InMemoryConnectionRepository(), ()).backends


def test_registry_requires_an_exact_registered_target_and_available_runtime(registry):
    class UnknownTarget(ResolvedPostgresConnection):
        pass

    gateway = Mock()
    target = resolved_connection(password="private-credential")
    unknown = UnknownTarget.model_validate(target.model_dump())
    for profiles, profile, runtime in (
        (registry, unknown, gateway),
        (BackendRegistry({}), target, gateway),
        (registry, target, None),
    ):
        with pytest.raises(BackendUnavailableError) as caught:
            profiles.resolve(profile, runtime)
        assert "private-credential" not in str(caught.value)
    assert not gateway.mock_calls


def test_resource_identity_is_independent_of_profile_role_and_secret(registry):
    target = resolved_connection(password="private-credential")

    def identity(**changes):
        adapter = registry.resolve(target.model_copy(update=changes), Mock())
        assert "private-credential" not in repr(adapter)
        return adapter.identity

    original = identity()
    assert original.resource == TargetResource(
        "postgresql", ("postgres.internal", target.port, "analytics")
    )
    assert original.profile_id == target.id
    assert original.role == "reader"
    assert "private-credential" not in repr(original)
    assert identity(password=SecretStr("replacement"), name="Renamed") == original
    for other in (
        identity(id="pg_" + "f" * 32),
        identity(revision=2),
        identity(username="Reader"),
        identity(owner_id=SCHEMII_CONNECTION_OWNER_ID, ownership="schemii"),
    ):
        assert other.resource == original.resource
        assert other != original
    for moved in (
        identity(host="other"),
        identity(port=target.port + 1),
        identity(database="Analytics"),
    ):
        assert moved.resource != original.resource


def test_discovery_routes_require_registration_and_never_fall_back(monkeypatch):
    api, gateway = client()
    profile = create_connection(api)
    root = f"/api/v1/connections/{profile['id']}"
    monkeypatch.setattr(
        api.app.state.services.connections, "backends", BackendRegistry({})
    )
    for response in (api.post(root + "/test"), api.get(root + "/namespaces")):
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "target_backend_unavailable"
        assert "database secret" not in response.text
    assert not gateway.connections


def test_managed_routes_bind_the_granted_profile_only_after_authorization(monkeypatch):
    app, auth, profile, _, gateway = _application()
    with auth.store.transaction(write=True) as state:
        state["users"]["reader"]["password_hash"] = password_hash("fixture-password")
    origin = default_trusted_origins().partition(",")[0]
    api = TestClient(app, base_url=origin, headers={"Origin": origin})
    api.cookies.set(COOKIE, auth.login("reader", "fixture-password")[0])
    root = f"/api/v1/connections/{profile.id}"
    registry = app.state.services.connections.backends
    resolve = Mock(wraps=registry.resolve)
    monkeypatch.setattr(registry, "resolve", resolve)
    gateway.test_connection = Mock(
        side_effect=PostgresConnectionCapacityError(
            "postgres.connections.maximum_total", 2, 2
        )
    )
    busy = api.post(root + "/test")
    assert busy.status_code == 503
    error = busy.json()["error"]
    assert error["code"] == "postgres_connection_capacity_reached"
    assert error["retryable"] and error["details"]["limit"] == 2
    target, runtime = resolve.call_args.args
    assert runtime is gateway
    assert target.owner_id == SCHEMII_CONNECTION_OWNER_ID
    assert target.username == profile.username
    assert target.password.get_secret_value() == "test-only-password"
    gateway.test_connection.assert_called_once_with(target)
    # This partial gateway has no namespace implementation.
    missing = api.get(root + "/namespaces")
    assert missing.status_code == 503
    assert missing.json()["error"]["code"] == PostgresDriverUnavailableError.code
    assert "test-only-password" not in busy.text + missing.text
    _revoke(auth)
    assert api.get(root + "/namespaces").status_code == 404
    assert api.post(root + "/test").status_code == 404
    assert resolve.call_count == 2


def test_readable_catalog_keeps_its_own_grants_and_never_retries_as_full(registry):
    responses = catalog_responses()
    grants = "schemii_report_readable_columns"
    responses[grants] = [{"relation_name": "orders", "column_name": "id"}]
    factory = FakeConnectFactory(responses)
    gateway = PsycopgPostgresGateway(connect_factory=factory)
    adapter = registry.resolve(resolved_connection(), gateway)

    full = adapter.introspect("public")
    catalog, readable = adapter.introspect_readable("public")
    assert catalog.fingerprint == full.fingerprint
    assert len(catalog.tables[0].columns) > 1
    assert readable == {("orders", "id")}
    assert len(factory.connections) == 2
    assert not any(grants in sql for sql, _ in factory.connections[0].executed)
    assert any(grants in sql for sql, _ in factory.connections[1].executed)
    del responses[grants]
    with pytest.raises(PostgresQueryError):
        adapter.introspect_readable("public")
    assert len(factory.connections) == 3
    assert all(conn.closed and conn.rollbacks == 1 for conn in factory.connections)
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0


def test_failed_probes_preserve_safe_gateway_errors_and_release_capacity(registry):
    target = resolved_connection(password="private-credential")
    factory = FakeConnectFactory(metadata_responses())
    factory.responses["schemii_connection_test"][0]["database"] = "other"
    gateway = PsycopgPostgresGateway(
        connect_factory=factory, limits=PostgresCatalogLimits(max_namespaces=1)
    )
    adapter = registry.resolve(target, gateway)
    with pytest.raises(PostgresDatabaseMismatchError):
        adapter.test_connection()
    with pytest.raises(PostgresCatalogLimitError) as caught:
        adapter.list_namespaces()
    assert caught.value.category == "namespaces"
    assert all(conn.closed for conn in factory.connections)
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0

    def refused(**parameters):
        raise OSError(parameters["password"])

    gateway = PsycopgPostgresGateway(connect_factory=refused)
    with pytest.raises(PostgresConnectionError) as failure:
        registry.resolve(target, gateway).test_connection()
    assert "private-credential" not in str(failure.value)
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0


def test_read_preserves_types_quoted_names_and_configured_limits(registry, monkeypatch):
    namespace = 'Mi.X"東京'
    factory = FakeConnectFactory(
        {
            "pg_backend_pid()": [{"database": "analytics", "backend_pid": 42}],
            "FROM pg_type": [{"oid": 1700, "data_type": "numeric"}],
        }
    )
    gateway = PsycopgPostgresGateway(
        connect_factory=factory, console_maximum_cell_bytes=32
    )
    adapter = registry.resolve(resolved_connection(), gateway)
    assert adapter.quote_identifier(namespace) == '"Mi.X""東京"'
    value = "café"

    def dispatch(connection, statement, consume):
        consume((Decimal("1.2300"), date(2026, 1, 2), b"\x00\xff", value, None))
        return (
            ("total", 1700),
            ("day", 1082),
            ("bytes", 17),
            ("label", 25),
            ("n", 23),
        ), "SELECT 1"

    monkeypatch.setattr(console, "execute_incremental", dispatch)
    query = ["SELECT total, day, bytes, label, n FROM orders"]
    (result,) = adapter.execute_read(namespace, query, on_started=lambda pid: pid == 42)
    assert result.columns[0].data_type == "numeric"
    assert result.rows == (("1.2300", "2026-01-02", "\\x00ff", "café", None),)
    assert (
        'SET LOCAL search_path TO "Mi.X""東京", pg_catalog',
        (),
    ) in factory.connections[0].executed
    value = "x" * 40
    with pytest.raises(PostgresConsoleLimitError):
        adapter.execute_read(namespace, query, on_started=lambda _: True)
    with pytest.raises(PostgresConsoleCancelledError):
        adapter.execute_read(namespace, query, on_started=lambda _: False)
    assert all(conn.closed for conn in factory.connections)
    assert gateway.observation_snapshot()["ordinary"]["permits"] == 0
