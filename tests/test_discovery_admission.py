"""Probe real connections and capacity with an offline SQL-counting driver."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace as NS

import pytest
from tests.test_metadata_target_checks import ACTOR, _service
from tests.test_postgres_gateway import FakeConnection, catalog_responses
from tests.test_workspace_operations import VersionedAdapter

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.service import PROVISION_CAPABILITY
from schemii.common.connections import routes
from schemii.common.connections.models import PostgresConnectionUpdate
from schemii.common.connections.operations import TargetOperation
from schemii.common.postgres.admission import admission_check
from schemii.common.postgres.gateway import PsycopgPostgresGateway


class ProbeDriver:
    def __init__(self, database):
        self.responses = catalog_responses()
        self.responses["schemii_report_readable_columns"] = []
        for key in ("schemii_catalog_metadata", "schemii_connection_test"):
            self.responses[key][0]["database"] = database
        self.opened = []
        self.on_open = None
        self.on_query = None
        self.gateway = PsycopgPostgresGateway(
            connect_factory=self,
            maximum_connections=1,
            maximum_connections_per_identity=1,
        )

    def __call__(self, **kwargs):
        connection = FakeConnection(self.responses)
        self.opened.append(connection)
        if self.on_open:
            self.on_open()
        rows = connection.rows_for

        def query(sql):
            if self.on_query:
                self.on_query(len(connection.executed))
            return rows(sql)

        connection.rows_for = query
        return connection

    def assert_released(self, queries):
        capacity = self.gateway._connection_capacity.snapshot()
        assert capacity["permits"] == capacity["connections"] == 0
        assert all(c.closed and c.rollbacks == 1 for c in self.opened)
        assert [len(c.executed) for c in self.opened] == queries


@contextmanager
def waiting_for_permit(monkeypatch, gateway, probe, *, monitor_identity=None):
    """Release the only permit once the worker has reached Condition.wait."""
    capacity = (
        gateway._monitor_capacity if monitor_identity else gateway._connection_capacity
    )
    identity = monitor_identity or "other"
    queued = Event()
    wait = capacity._condition.wait

    def waiting(timeout):
        queued.set()
        return wait(timeout)

    monkeypatch.setattr(capacity._condition, "wait", waiting)
    assert capacity.acquire(identity, 0) is None
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(probe)
        try:
            assert queued.wait(3)
            yield future
        finally:
            capacity.release(identity)


def probe_request(connections, gateway, actor, profile, operation):
    services = NS(connections=connections, postgres=gateway)
    request = NS(app=NS(state=NS(services=services)), state=NS())
    handler = (
        routes.list_connection_namespaces
        if operation == "namespaces"
        else routes.test_connection
    )
    return handler(profile.id, request, "schemii", NS(user_id=actor))


def revoke(connections):
    with connections._auth.store.transaction(write=True) as state:
        state["roles"]["author"]["connections"].clear()


@pytest.mark.parametrize(("operation", "count"), [("namespaces", 6), ("test", 5)])
@pytest.mark.parametrize(
    "change", ["grant", "binding", "revision", "stable", "private"]
)
def test_discovery_after_real_capacity_wait(monkeypatch, operation, count, change):
    service, profile = _service(managed=change != "private")
    connections = service._connections._connections
    driver = ProbeDriver(profile.database)

    def probe():
        return probe_request(connections, driver.gateway, ACTOR, profile, operation)

    with waiting_for_permit(monkeypatch, driver.gateway, probe) as future:
        if change == "binding":
            monkeypatch.setattr(VersionedAdapter, "generation", 2)
        elif change == "revision":
            # A writer in a different process does not share the service's lock.
            connections._repository.update(
                profile.owner_id,
                profile.id,
                PostgresConnectionUpdate(
                    expected_revision=profile.revision, name="Updated"
                ),
            )
        elif change == "grant":
            revoke(connections)
    if change in {"private", "stable"}:
        result = future.result()
        assert (
            result.connection_id == profile.id
            if operation == "namespaces"
            else result.ok
        )
        driver.assert_released([count])
    else:
        with pytest.raises(ApiProblem) as denied:
            future.result()
        assert denied.value.status_code == (404 if change == "grant" else 409)
        assert profile.id not in str(denied.value) and not denied.value.details
        driver.assert_released([])
        if change == "grant":
            with pytest.raises(ApiProblem):
                probe()
            driver.assert_released([])
        else:
            result = probe()
            assert (
                result.connection_id == profile.id
                if operation == "namespaces"
                else result.ok
            )
            driver.assert_released([count])


@pytest.mark.parametrize(
    "when", ["connected", "begin", "setup", "metadata", "delivery"]
)
def test_grant_lost_before_next_sql_or_delivery(when):
    service, profile = _service(managed=True)
    connections = service._connections._connections
    driver = ProbeDriver(profile.database)
    allowed = {"connected": 0, "begin": 1, "setup": 4, "metadata": 5, "delivery": 6}[
        when
    ]
    if not allowed:
        driver.on_open = lambda: revoke(connections)
    else:
        driver.on_query = lambda n: n == allowed and revoke(connections)
    with pytest.raises(ApiProblem) as denied:
        probe_request(connections, driver.gateway, ACTOR, profile, "namespaces")
    assert (denied.value.status_code, denied.value.code) == (
        404,
        "connection_not_found",
    )
    driver.assert_released([allowed])


@pytest.mark.parametrize(
    "operation", ["namespace_exists", "introspect", "introspect_readable"]
)
def test_direct_catalog_gateway_after_connection_wait(operation):
    service, profile = _service(managed=True)
    access = service._connections
    driver = ProbeDriver(profile.database)
    driver.on_open = lambda: revoke(access._connections)
    required = (
        TargetOperation.INSPECT_READABLE
        if operation == "introspect_readable"
        else TargetOperation.INSPECT_CATALOG
    )
    with (
        pytest.raises(ApiProblem) as denied,
        routes.discovery_errors(),
        access.use_operation(ACTOR, profile.id, required, driver.gateway) as target,
    ):
        getattr(driver.gateway, operation)(target.connection, "public")
    assert denied.value.status_code == 404
    driver.assert_released([0])


def test_admin_test_requires_current_provisioner_after_connect():
    service, profile = _service(managed=True)
    connections = service._connections._connections
    driver = ProbeDriver(profile.database)

    def admin(value):
        with connections._auth.store.transaction(write=True) as state:
            state["roles"]["author"]["capabilities"] = (
                [PROVISION_CAPABILITY] if value else []
            )

    def probe():
        with (
            routes.discovery_errors(),
            connections.use_managed_test(ACTOR, profile.id, driver.gateway) as target,
        ):
            return routes.connection_test_result(target)

    admin(True)
    driver.on_open = lambda: admin(False)
    with pytest.raises(ApiProblem) as denied:
        probe()
    assert denied.value.status_code == 403
    driver.assert_released([0])
    admin(True)
    driver.on_open = None
    assert probe().ok
    driver.assert_released([0, 5])


def test_admission_is_scoped_to_one_resolved_instance_and_unwinds_on_denial():
    service, profile = _service(managed=True)
    peer, same_profile = _service(managed=False)
    assert same_profile.id == profile.id
    driver = ProbeDriver(profile.database)
    operation = TargetOperation.INSPECT_CATALOG
    with (
        pytest.raises(ApiProblem),
        routes.discovery_errors(),
        service._connections.use_operation(
            ACTOR, profile.id, operation, driver.gateway
        ) as original,
    ):
        with peer._connections.use_operation(
            ACTOR, profile.id, operation, driver.gateway
        ) as other:
            revoke(service._connections._connections)
            assert driver.gateway.namespace_exists(other.connection, "public")
            assert admission_check(original.connection.model_copy()) is None
            driver.gateway.namespace_exists(original.connection, "public")
    driver.assert_released([6])
    assert (
        admission_check(original.connection)
        is admission_check(other.connection)
        is None
    )


@pytest.mark.parametrize("change", ["disabled", "operation"])
def test_actor_and_operation_checked_after_connect(monkeypatch, change):
    service, profile = _service(managed=True)
    connections = service._connections._connections
    driver = ProbeDriver(profile.database)

    def change_access():
        if change == "disabled":
            with connections._auth.store.transaction(write=True) as state:
                state["users"][ACTOR]["disabled"] = True
        else:
            monkeypatch.setattr(
                VersionedAdapter,
                "operations",
                VersionedAdapter.operations - {TargetOperation.LIST_NAMESPACES},
            )

    driver.on_open = change_access
    with pytest.raises(ApiProblem) as denied:
        probe_request(connections, driver.gateway, ACTOR, profile, "namespaces")
    assert denied.value.status_code == (404 if change == "disabled" else 403)
    driver.assert_released([0])
