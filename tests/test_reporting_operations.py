"""Operation authorization at the model, report and delivery boundaries."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import BackendRegistry, TargetResource
from schemii.common.connections.models import (
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
)
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.metadata.models import LOCAL_PROTOTYPE_USER_ID as OWNER
from schemii.common.postgres.adapter import PostgresAdapter
from schemii.main import create_app, create_services
from schemii.schemer.access import OwnerReportAccess, prepare_dashboard
from schemii.schemer.streaming import events
from schemii.schemoo.catalog import ModelCatalogs
from test_shared_report_access import shared as shared

pytest_plugins = ["inspection_fixtures"]


@pytest.fixture
def versioned():
    # The fake adapter distinguishes resources even when their catalog, profile
    # revision and network fields are all identical.
    state = SimpleNamespace(name="first", generation=1, source_only=False)

    class Versioned(PostgresAdapter):
        @staticmethod
        def identity_for(profile):
            identity = PostgresAdapter.identity_for(profile)
            name = (
                state.name
                if not state.source_only or profile.ownership == "user"
                else "first"
            )
            return replace(
                identity,
                resource=TargetResource("postgresql", (name,), state.generation),
            )

    return state, Versioned


@pytest.fixture
def source(versioned):
    state, adapter = versioned
    services = create_services()
    services.connections.backends = BackendRegistry({"postgresql": adapter})
    profile = services.connections.create(
        OWNER,
        PostgresConnectionCreate(
            name="Sales", host="localhost", database="warehouse", username="reader"
        ),
    )
    live = SimpleNamespace(tables=[], relationships=[], fingerprint="native-hash")
    gateway = Mock()
    gateway.introspect.return_value = live
    services = replace(services, postgres=gateway)
    with TestClient(create_app(services), base_url="http://localhost") as client:
        yield SimpleNamespace(
            state=state,
            adapter=adapter,
            profile=profile,
            live=live,
            services=services,
            gateway=gateway,
            client=client,
        )


def inspect_model(source):
    response = source.client.get(
        "/api/v1/schemoo/catalog",
        params={"connection_id": source.profile.id, "namespace": "public"},
    )
    assert response.status_code == 200
    catalog = response.json()
    assert catalog["fingerprint"] == "native-hash"
    assert "reader" not in response.text and "first" not in response.text
    return {
        "name": "Sales",
        "connectionId": source.profile.id,
        "namespace": "public",
        "sourceToken": catalog["sourceToken"],
        "catalogFingerprint": catalog["fingerprint"],
    }


@pytest.mark.parametrize(
    "change",
    [
        "resource",
        "generation",
        "revision",
        "namespace",
        "missing",
        "schema",
        "database",
    ],
)
def test_creation_rejects_changed_inspection_and_never_substitutes_fresh_evidence(
    source, change
):
    body = inspect_model(source)
    if change == "resource":
        source.state.name = "second"
    elif change == "generation":
        source.state.generation += 1
    elif change == "revision":
        source.services.connections.update(
            OWNER,
            source.profile.id,
            PostgresConnectionUpdate(expected_revision=1, name="Changed"),
        )
    elif change == "namespace":
        body["namespace"] = "other"
    elif change == "missing":
        body.pop("sourceToken")
    elif change == "database":
        body["database"] = "other"
    else:
        source.live.fingerprint = "changed"
    response = source.client.post("/api/v1/schemoo/models", json=body)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "model_source_changed"
    assert source.services.models.list(OWNER) == []
    assert source.gateway.introspect.call_count == (
        2 if change in {"schema", "database"} else 1
    )


def test_creation_preserves_native_hash_and_rechecks_after_inspection(source):
    body = inspect_model(source)
    saved = source.client.post("/api/v1/schemoo/models", json=body)
    assert saved.status_code == 201
    assert saved.json()["catalogFingerprint"] == body["catalogFingerprint"]
    assert "sourceToken" not in saved.json()

    def rotate(*args):
        source.state.generation += 1
        return source.live

    source.gateway.introspect.side_effect = rotate
    assert source.client.post("/api/v1/schemoo/models", json=body).status_code == 409
    assert len(source.services.models.list(OWNER)) == 1


def test_legacy_postgres_create_distinguishes_absent_and_invalid_evidence(source):
    source.services.connections.backends = BackendRegistry(
        {"postgresql": PostgresAdapter}
    )
    body = {"name": "Sales", "connectionId": source.profile.id, "namespace": "public"}
    for evidence in (
        {"catalogFingerprint": ""},
        {"catalogFingerprint": "old"},
        {"sourceToken": None},
    ):
        response = source.client.post(
            "/api/v1/schemoo/models", json={**body, **evidence}
        )
        assert response.status_code == 409
    assert not source.services.models.list(OWNER)
    saved = source.client.post("/api/v1/schemoo/models", json=body)
    assert saved.status_code == 201
    assert saved.json()["catalogFingerprint"] == source.live.fingerprint


@pytest.mark.parametrize(
    "operation", [TargetOperation.MODEL_READ, TargetOperation.INSPECT_CATALOG]
)
def test_catalog_cache_reauthorizes_and_isolates_products_and_generations(
    source, operation
):
    connections = source.services.connections
    catalogs = ModelCatalogs()
    scope = SimpleNamespace(
        connections=connections.for_product("schemoo"), postgres=source.gateway
    )

    def read():
        return catalogs.get(scope, OWNER, source.profile.id, "public")

    read()
    read()
    assert source.gateway.introspect.call_count == 1
    scope.connections = OwnerReportAccess(source.services, None, OWNER, "report", None)
    read()
    assert source.gateway.introspect.call_count == 2
    scope.connections = connections.for_product("schemoo")
    source.state.generation += 1
    read()
    assert source.gateway.introspect.call_count == 3
    source.adapter.operations = source.adapter.operations - {operation}
    with pytest.raises(ConnectionTargetForbiddenError) as denied:
        read()
    assert denied.value.code == "target_operation_unsupported"
    assert source.gateway.introspect.call_count == 3


def test_shared_source_uses_resource_identity_and_rechecks_both_profiles(
    shared, versioned
):
    state, adapter = versioned
    shared.services.connections.backends = BackendRegistry({"postgresql": adapter})
    args = shared.request, "viewer", shared.dashboard.id
    _, scoped, _ = prepare_dashboard(*args)
    state.source_only = True
    state.name = "other"
    for action in (scoped.report_access.check, lambda: prepare_dashboard(*args)):
        with pytest.raises(ApiProblem) as denied:
            action()
        assert denied.value.code == "report_source_mismatch"
    assert shared.uses == []


def test_report_keeps_pinned_scope_and_resolves_only_granted_operations(
    shared, versioned
):
    state, adapter = versioned
    shared.services.connections.backends = BackendRegistry({"postgresql": adapter})
    shared.grant["can_export"] = True
    _, scoped, _ = prepare_dashboard(
        shared.request, "viewer", shared.dashboard.id, export=True
    )
    access = scoped.report_access
    args = "viewer", shared.grant["connection_id"]
    expected = access.check_operation(*args, TargetOperation.REPORT_EXPORT)
    assert expected.product == "schemer" and expected.actor_id == "viewer"
    with pytest.raises(ConnectionTargetForbiddenError):
        access.check_operation(*args, TargetOperation.INSPECT_CATALOG)
    with pytest.raises(ApiProblem):
        access.check_operation(*args, TargetOperation.REPORT_READ)
    with pytest.raises(ApiProblem):
        access.check_operation(
            *args,
            TargetOperation.REPORT_EXPORT,
            expected=replace(expected, actor_id="another"),
        )
    with pytest.raises(ApiProblem):
        scoped.console.reserve_read_target(
            "viewer",
            connection_id=args[1],
            database="sales",
            connection_access=object(),
        )
    scoped.console.reserve_read_target(
        "viewer", connection_id=args[1], database="sales", connection_access=access
    )
    _, options = shared.calls[0]
    assert options["operation"] is TargetOperation.REPORT_EXPORT
    assert options["expected"] == expected
    assert options["connection_access"] is access
    state.generation += 1
    with pytest.raises(ApiProblem) as stale:
        access.check()
    assert stale.value.code == "report_connection_changed"
    assert shared.uses == []


def test_report_read_cannot_be_used_for_a_direct_export(shared):
    _, scoped, _ = prepare_dashboard(shared.request, "viewer", shared.dashboard.id)
    model = scoped.models.get("viewer", shared.model.id)

    async def stream():
        return [
            event
            async for event in events(
                scoped,
                "viewer",
                model,
                [{"tileId": "sales", "plan": {"sql": "SELECT 1"}}],
                export=True,
            )
        ]

    frames = asyncio.run(stream())
    assert [item["type"] for item in frames] == ["error", "end"]
    assert frames[0]["code"] == "report_action_forbidden"
    assert shared.calls == []


def test_report_page_discards_results_after_generation_change(shared, versioned):
    state, adapter = versioned
    shared.services.connections.backends = BackendRegistry({"postgresql": adapter})
    _, scoped, _ = prepare_dashboard(shared.request, "viewer", shared.dashboard.id)

    def page(*args, connection_access):
        assert connection_access is scoped.report_access
        state.generation += 1
        return "withheld"

    shared.services.console.page = page
    with pytest.raises(ApiProblem) as denied:
        scoped.console.page(
            "viewer",
            None,
            "execution",
            "result",
            None,
            connection_access=scoped.report_access,
        )
    assert denied.value.code == "report_connection_changed"


def test_catalog_traces_installed_gateway_for_both_native_visibility_modes(
    inspection_baseline,
):
    documents = inspection_baseline.documents
    gateway = {
        op["implementationObjectId"]: op["name"]
        for op in documents["database"]["operations"]
    }
    routes = {route["id"]: route["journey"] for route in documents["system"]["routes"]}
    for route in ("get:/api/v1/schemoo/catalog", "post:/api/v1/schemoo/models"):
        journey = routes[route]
        assert journey["status"] == "complete"
        called = {
            gateway[node["objectId"]]
            for node in journey["nodes"]
            if node["evidence"]["kind"] == "installed-postgres-gateway"
            and node["objectId"] in gateway
        }
        assert {"introspect", "introspect_readable"} <= called
