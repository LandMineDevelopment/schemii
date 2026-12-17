from __future__ import annotations

import json

from fastapi.testclient import TestClient

from schemii.main import create_app

pytest_plugins = ["inspection_fixtures"]

WORKSPACES = "/api/v1/schemii/workspaces"


def test_developer_database_inspection_is_opt_in_and_hidden_from_openapi(
    inspection_http_documents,
) -> None:
    disabled = TestClient(create_app(), base_url="http://localhost")
    enabled = TestClient(
        create_app(developer_inspection=True),
        base_url="http://localhost",
    )

    assert disabled.get("/_developer/database").status_code == 404
    response = enabled.get("/_developer/database")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == inspection_http_documents["documents"]["database"]
    assert "/_developer/database" not in enabled.get("/openapi.json").json()["paths"]


def test_database_inspection_derives_the_runtime_contract_calls_and_queries(
    inspection_baseline,
) -> None:
    document = inspection_baseline.documents["database"]

    assert document["schemaVersion"] == 1
    assert document["analysis"]["kind"] == "bounded-python-source"
    assert document["analysis"]["generation"] == "application-startup"
    assert document["analysis"]["callGraph"] == "recursive-first-party-calls"
    assert document["analysis"]["queryDiscovery"] == "referenced-static-query-constants"
    assert document["analysis"]["serviceBinding"] == "runtime-protocol-match"
    assert document["analysis"]["truncated"] == {
        "callables": False,
        "objects": False,
        "queries": False,
        "source": False,
    }

    objects = {item["id"]: item for item in document["objects"]}
    gateway = document["gateway"]
    assert gateway["serviceName"] == "postgres"
    assert objects[gateway["contractObjectId"]]["qualname"] == "PostgresGateway"
    assert (
        objects[gateway["implementationObjectId"]]["qualname"]
        == "PsycopgPostgresGateway"
    )

    operations = {item["name"]: item for item in document["operations"]}
    assert list(operations) == [
        "test_connection",
        "namespace_exists",
        "list_namespaces",
        "introspect",
        "introspect_readable",
        "table_emptiness",
        "table_column_rebuild_blockers",
        "execute_console",
        "open_console_read_session",
        "open_console_transaction",
        "cancel_console",
        "validate_column_conversion",
        "execute_migration",
        "transaction_status",
    ]
    assert operations["test_connection"]["returnAnnotation"] == (
        "PostgresConnectionTestResult"
    )
    assert operations["introspect"]["returnAnnotation"] == "PostgresCatalog"
    assert operations["execute_console"]["returnAnnotation"] == (
        "tuple[ConsoleQueryResult, Ellipsis]"
    )
    assert operations["open_console_read_session"]["returnAnnotation"] == (
        "PostgresConsoleReadSession"
    )
    assert [
        item["name"] for item in operations["introspect"]["parameters"]
    ] == ["connection", "namespace"]
    assert all(
        len(operation["implementationDigest"]) == 64
        for operation in operations.values()
    )

    callables = {item["objectId"]: item for item in document["callables"]}
    introspect = callables[operations["introspect"]["implementationObjectId"]]
    readable = callables[operations["introspect_readable"]["implementationObjectId"]]
    snapshot_id, = [call["objectId"] for call in introspect["calls"]
                    if objects[call["objectId"]]["name"] == "_catalog_snapshot"]
    assert snapshot_id in {call["objectId"] for call in readable["calls"]}
    snapshot = callables[snapshot_id]
    call_names = [objects[item["objectId"]]["name"] for item in snapshot["calls"]]
    assert call_names[:4] == [
        "_validated_namespace",
        "admission_check",
        "_connect",
        "_begin_read_only",
    ]
    assert "_introspect_connection" in call_names
    assert call_names[-1] == "_cleanup"

    query_names = {item["name"] for item in document["queries"]}
    assert query_names == {
        "COLUMNS_QUERY",
        "CONNECTION_TEST_QUERY",
        "CONSTRAINTS_QUERY",
        "FUNCTIONS_QUERY",
        "INDEXES_QUERY",
        "METADATA_QUERY",
        "NAMESPACE_EXISTS_QUERY",
        "NAMESPACES_QUERY",
        "READABLE_COLUMNS_QUERY",
        "TABLES_QUERY",
        "TRIGGERS_QUERY",
        "TYPES_QUERY",
        "VIEWS_QUERY",
    }
    introspection_callables = [
        introspect,
        snapshot,
        callables[
            next(
                item["objectId"]
                for item in snapshot["calls"]
                if objects[item["objectId"]]["name"] == "_introspect_connection"
            )
        ],
    ]
    introspection_query_ids = {
        query_id
        for callable_item in introspection_callables
        for call in callable_item["calls"]
        for query_id in call["queryIds"]
    }
    assert {
        query["name"]
        for query in document["queries"]
        if query["id"] in introspection_query_ids
    } == query_names - {"CONNECTION_TEST_QUERY", "NAMESPACES_QUERY", "READABLE_COLUMNS_QUERY"}
    readable_ids = {query_id for call in readable["calls"] for query_id in call["queryIds"]}
    assert {query["name"] for query in document["queries"] if query["id"] in readable_ids} == {
        "READABLE_COLUMNS_QUERY"
    }

    for query in document["queries"]:
        assert query["statement"] == "SELECT"
        assert query["location"]["path"] == "schemii/common/postgres/queries.py"
        assert query["location"]["definitionLine"] is not None
        assert query["marker"].startswith("schemii_")
        assert len(query["sha256"]) == 64
        assert query["truncated"] is False
    assert next(
        query
        for query in document["queries"]
        if query["name"] == "NAMESPACE_EXISTS_QUERY"
    )["placeholderCount"] == 1
    assert next(
        query
        for query in document["queries"]
        if query["name"] == "CONNECTION_TEST_QUERY"
    )["resultColumns"] == ("database", "server_version")
    assert next(
        query
        for query in document["queries"]
        if query["name"] == "NAMESPACE_EXISTS_QUERY"
    )["resultColumns"] == ("namespace_exists",)
    assert all(query["resultColumns"] for query in document["queries"])
    assert "pg_catalog.pg_namespace" in next(
        query
        for query in document["queries"]
        if query["name"] == "NAMESPACE_EXISTS_QUERY"
    )["catalogObjects"]


def test_database_inspection_is_static_bounded_and_contains_no_runtime_values(
    inspection_baseline,
) -> None:
    document = inspection_baseline.documents["database"]

    serialized = json.dumps(document, default=dict)
    assert '"/home/' not in serialized
    assert '"/opt/' not in serialized
    assert "postgres.internal" not in serialized
    assert all(
        len(item["source"]["text"] or "") <= document["analysis"]["sourceLimit"]
        for item in document["objects"]
    )
    assert (
        sum(len(item["source"]["text"] or "") for item in document["objects"])
        <= document["analysis"]["totalSourceLimit"]
    )
    assert sum(len(item["sql"]) for item in document["queries"]) <= document[
        "analysis"
    ]["totalQuerySourceLimit"]
    assert {item["statement"] for item in document["inlineStatements"]} == {
        "BEGIN",
        "SELECT",
        "SET",
    }
    assert all(item["readOnly"] for item in document["inlineStatements"])


def test_query_module_locations_are_parsed_once_per_document(monkeypatch):
    from schemii.common.postgres import inspection

    reads = []
    source = "ONE_QUERY = 'SELECT 1'\nTWO_QUERY = 'SELECT 2'\n"

    def read(module):
        reads.append(module)
        return source

    monkeypatch.setattr(inspection.inspect, "getsource", read)
    for expected in (1, 2):
        queries = inspection._QueryRegistry()
        for name in ("ONE_QUERY", "TWO_QUERY", "ONE_QUERY"):
            key = queries.register(name, "SELECT 1", subject=read)
            assert queries.records[key]["location"]["definitionLine"] == expected + (name == "TWO_QUERY")
        assert len(reads) == expected
        source = "\n" + source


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
