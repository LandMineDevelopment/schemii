"""Authorization at workspace import, live catalog and relation boundaries."""

from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from schemii.common.backends import BackendRegistry, TargetResource
from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import (
    ConnectionNotFoundError,
    InMemoryConnectionRepository,
)
from schemii.common.postgres.adapter import PostgresAdapter
from schemii.common.postgres.console.models import ConsoleResultColumn
from schemii.common.postgres.models import build_postgres_catalog
from schemii.schemii.catalog.service import RelationBrowserService
from tests.test_api import client, create_connection, create_workspace
from tests.test_schemii_managed_background_connections import _application, _revoke


pytest_plugins = ["inspection_fixtures"]
WORKSPACES = "/api/v1/schemii/workspaces"


def workspace_connections(
    actor: str, connection_id: str, database: str = "analytics"
) -> ConnectionService:
    """Seed a real access service with the ID retained by a workspace fixture."""
    service = ConnectionService(InMemoryConnectionRepository(), ())
    with patch("schemii.common.connections.store.secrets") as random:
        random.token_hex.return_value = connection_id.removeprefix("pg_")
        profile = service.create(
            actor,
            PostgresConnectionCreate(
                name="Reporting",
                host="source",
                database=database,
                username="reader",
                password="fixture-only",
            ),
        )
    assert profile.id == connection_id
    return service


class VersionedAdapter(PostgresAdapter):
    """Two generations can expose exactly the same PostgreSQL catalog."""

    generation = 1

    @classmethod
    def identity_for(cls, profile):
        identity = PostgresAdapter.identity_for(profile)
        return replace(
            identity,
            resource=TargetResource(
                "postgresql", identity.resource.parts, cls.generation
            ),
        )


@pytest.mark.parametrize("when", ["inspection", "persistence"])
def test_stale_import_rolls_back_every_workspace_record(monkeypatch, when):
    api, gateway = client()
    services = api.app.state.services
    services.connections.backends = BackendRegistry({"postgresql": VersionedAdapter})
    profile = create_connection(api)
    holder, method = (
        (gateway, "introspect")
        if when == "inspection"
        else (services.designs, "initialize")
    )
    original = getattr(holder, method)

    def switch(*args, **kwargs):
        result = original(*args, **kwargs)
        monkeypatch.setattr(VersionedAdapter, "generation", 2)
        return result

    monkeypatch.setattr(holder, method, switch)
    response = api.post(
        f"{WORKSPACES}/postgres",
        json={"connectionId": profile["id"], "namespace": "public"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "connection_changed"
    assert api.get(WORKSPACES).json()["workspaces"] == []
    assert not services.migrations._repository._baselines


def test_disabled_operations_fail_before_gateway_or_credential(monkeypatch):
    api, gateway = client()
    profile = create_connection(api)
    workspace = create_workspace(api, profile["id"])
    root = f"{WORKSPACES}/{workspace['id']}"
    ref = api.get(f"{root}/relations").json()["relations"][0]["ref"]
    services = api.app.state.services
    resolve = Mock(side_effect=AssertionError("resolved a disabled target"))
    monkeypatch.setattr(services.connections._repository, "resolve", resolve)
    gateway.connections.clear()
    monkeypatch.setattr(
        PostgresAdapter,
        "operations",
        PostgresAdapter.operations - {TargetOperation.BROWSE_ROWS},
    )
    rows = api.get(f"{root}/relations/{ref}/rows")
    monkeypatch.setattr(PostgresAdapter, "operations", frozenset())
    for response in (
        rows,
        api.get(f"{root}/relations"),
        api.get(f"{root}/catalog"),
        api.post(
            f"{WORKSPACES}/postgres",
            json={"connectionId": profile["id"], "namespace": "public"},
        ),
        api.put(
            f"{root}/layout",
            json={"expectedRevision": 1, "expectedConnectionRevision": 1, "tables": []},
        ),
    ):
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "target_operation_unsupported"
        assert profile["id"] not in response.text
    assert not gateway.connections
    resolve.assert_not_called()


def test_relation_handles_reject_new_generation_before_sql(monkeypatch):
    api, gateway = client()
    services = api.app.state.services
    services.connections.backends = BackendRegistry({"postgresql": VersionedAdapter})
    profile = create_connection(api)
    workspace = create_workspace(api, profile["id"])
    root = f"{WORKSPACES}/{workspace['id']}/relations"
    inspect = gateway.introspect

    def two_tables(*args):
        catalog = inspect(*args)
        second = catalog.tables[0].model_copy(update={"name": "another"})
        return build_postgres_catalog(
            **catalog.model_dump(exclude={"fingerprint", "tables"}),
            tables=(*catalog.tables, second),
        )

    sent = []

    def execute(connection, namespace, statements, *, on_started):
        assert on_started(7)
        sent.append(VersionedAdapter.generation)
        return [
            Mock(
                rows=[(VersionedAdapter.generation,), (9,)],
                columns=[ConsoleResultColumn(name="id", data_type="bigint")],
                truncated=False,
            )
        ]

    monkeypatch.setattr(gateway, "introspect", two_tables)
    gateway.execute_console = execute
    first = api.get(root, params={"pageSize": 1}).json()
    ref = first["relations"][0]["ref"]
    assert first["nextCursor"]
    rows = api.get(f"{root}/{ref}/rows", params={"pageSize": 1}).json()
    assert rows["rows"] == [[1]] and rows["nextCursor"]
    gateway.connections.clear()
    monkeypatch.setattr(VersionedAdapter, "generation", 2)
    assert api.get(root, params={"cursor": first["nextCursor"]}).status_code == 409
    for suffix in ("", "/lineage", "/rows"):
        assert api.get(f"{root}/{ref}{suffix}").status_code == 404
    assert not gateway.connections
    second = api.get(root).json()
    assert second["catalogFingerprint"] == first["catalogFingerprint"]
    new_ref = second["relations"][0]["ref"]
    assert new_ref != ref
    new_rows = f"{root}/{new_ref}/rows"
    assert api.get(new_rows, params={"cursor": rows["nextCursor"]}).status_code == 409
    assert api.get(new_rows, params={"pageSize": 1}).json()["rows"] == [[2]]
    assert sent == [1, 2]


@pytest.mark.parametrize("when", ["inspection", "admission", "delivery"])
def test_managed_browse_rechecks_grant_before_dispatch_and_delivery(when):
    app, auth, _, workspace, gateway = _application()
    services = app.state.services
    browser = RelationBrowserService(
        connections=services.connections.for_product("schemii"),
        workspaces=services.workspaces,
        postgres=gateway,
    )
    first = browser.list("reader", workspace.id, cursor=None, page_size=1, search=None)
    ref = first.relations[0].ref
    sent = []
    inspect = gateway.introspect

    def introspect(*args):
        result = inspect(*args)
        if when == "inspection":
            _revoke(auth)
        return result

    def execute(connection, namespace, statements, *, on_started):
        if when == "admission":
            _revoke(auth)
        assert on_started(7)
        sent.extend(statements)
        _revoke(auth)
        return [Mock(rows=[("private",)], columns=[], truncated=False)]

    gateway.introspect = introspect
    gateway.execute_console = execute
    with pytest.raises(ConnectionNotFoundError):
        browser.rows("reader", workspace.id, ref, cursor=None, page_size=1)
    assert len(sent) == (1 if when == "delivery" else 0)


def test_workspace_journeys_reach_real_gateway_operations(inspection_baseline):
    documents = inspection_baseline.documents
    routes = {route["id"]: route for route in documents["system"]["routes"]}
    operations = {
        operation["name"]: operation["implementationObjectId"]
        for operation in documents["database"]["operations"]
    }
    root = WORKSPACES + "/{workspace_id}"
    for route_id, operation in (
        (f"post:{WORKSPACES}/postgres", "introspect"),
        (f"put:{root}/layout", "introspect"),
        (f"get:{root}/catalog", "introspect"),
        (f"get:{root}/relations", "introspect"),
        (f"get:{root}/relations/{{relation_ref}}/rows", "execute_console"),
        (f"post:{root}/migration-plans", "introspect"),
    ):
        journey = routes[route_id]["journey"]
        assert journey["status"] == "complete", route_id
        assert any(
            node["objectId"] == operations[operation]
            and node["evidence"]["kind"] == "installed-postgres-gateway"
            for node in journey["nodes"]
        ), route_id
