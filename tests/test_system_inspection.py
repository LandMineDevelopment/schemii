from __future__ import annotations

import json
import ast
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import InMemoryConnectionRepository
from schemii.common.metadata import MetadataRepositories
from schemii.common.postgres import PsycopgPostgresGateway
from schemii.common import system_inspection
from schemii.common.system_inspection import build_developer_system_document
from schemii.main import ApplicationServices, create_app
from schemii.schemii.designs.store import InMemoryDesignRepository
from schemii.schemii.workspaces.store import InMemoryWorkspaceRepository

pytest_plugins = ["inspection_fixtures"]


class _IterationOwner:
    def run(self):
        for provider in self.providers:
            provider.run()
            provider.other()
        provider.run()
        return [provider.run() for provider in self.providers]


class _FirstIterationProvider:
    def run(self):
        raise AssertionError("Source analysis must not execute a provider")

    def other(self):
        raise AssertionError("Source analysis must not execute a provider")


class _SecondIterationProvider(_FirstIterationProvider):
    def run(self):
        raise AssertionError("Source analysis must not execute a provider")


def test_runtime_iterations_are_derived_once_and_keep_exact_receiver_and_line_scope(monkeypatch):
    from schemii.common.source_inspection import SourceRegistry

    registry = SourceRegistry()
    index = system_inspection.RuntimeBindingIndex(SimpleNamespace(), registry)
    index.field_types[(_IterationOwner, "providers")] = (
        _FirstIterationProvider, _SecondIterationProvider,
    )
    tree = registry.source_tree(_IterationOwner.run)
    calls = sorted(
        (node for node in ast.walk(tree) if isinstance(node, ast.Call)),
        key=lambda node: node.lineno,
    )
    original_walk = ast.walk
    traversals = []

    def walk(subject_tree):
        traversals.append(subject_tree)
        return original_walk(subject_tree)

    monkeypatch.setattr(ast, "walk", walk)
    for call in (calls[0], calls[-1]):
        resolved = index.resolve_all(call.func, callable_subject=_IterationOwner.run)
        assert tuple(item.subject for item in resolved) == (
            _FirstIterationProvider.run, _SecondIterationProvider.run,
        )
        assert all(item.resolution == "runtime-iteration" for item in resolved)
    # Inherited methods stay deduplicated; the same variable outside its source
    # loop does not acquire receiver evidence from a different line.
    assert tuple(item.subject for item in index.resolve_all(
        calls[1].func, callable_subject=_IterationOwner.run,
    )) == (_FirstIterationProvider.other,)
    assert index.resolve_all(calls[2].func, callable_subject=_IterationOwner.run)[0].subject is None
    assert traversals == [tree]


def test_runtime_binding_resolves_nested_installed_services_without_name_special_cases():
    from schemii.common.ai.credential_lifecycle import record_activity
    from schemii.common.source_inspection import SourceRegistry

    services = create_app().state.services
    index = system_inspection.RuntimeBindingIndex(services, SourceRegistry())
    call = ast.parse("request.app.state.services.metadata.ai_credentials.touch_activity(owner)").body[0].value
    resolved = index.resolve(call.func, callable_subject=record_activity)
    assert resolved.subject is type(services.metadata.ai_credentials).touch_activity
    assert resolved.resolution == "runtime-service"
    unknown = ast.parse("request.app.state.services.metadata.missing.touch_activity(owner)").body[0].value
    assert index.resolve(unknown.func, callable_subject=record_activity).subject is None


def test_runtime_binding_uses_exact_application_state_receiver_for_scoped_services(monkeypatch):
    from schemii.common.auth.managed_connections import (
        list_schemii_connections,
        test_schemii_connection,
    )
    from schemii.common.connections.service import ConnectionService
    from schemii.common.source_inspection import SourceRegistry

    monkeypatch.setattr(ConnectionService, "__hash__", None)
    application = create_app()
    services = application.state.services
    index = system_inspection.RuntimeBindingIndex(
        services, SourceRegistry(), application_state=application.state._state,
    )
    call = ast.parse("_connections(request).list_schemii_owned()").body[0].value
    resolved = index.resolve(call.func, callable_subject=list_schemii_connections)

    assert resolved.subject is ConnectionService.list_schemii_owned
    assert resolved.resolution == "runtime-receiver"
    test_call = ast.parse("_connections(request).use(owner_id, connection_id)").body[0].value
    test_resolved = index.resolve(test_call.func, callable_subject=test_schemii_connection)

    assert test_resolved.subject is ConnectionService.use
    assert test_resolved.resolution == "runtime-receiver"


def test_configured_service_graph_fits_binding_index_without_truncation(
    monkeypatch, tmp_path,
):
    from pathlib import Path

    from schemii.common.api.runtime import RuntimeConfig
    from schemii.common.metadata.database import MetadataMigrator
    from schemii.schemii.console.repository import PostgresConsoleRepository

    import schemii.common.metadata.factory as metadata_factory

    monkeypatch.setattr(MetadataMigrator, "migrate", lambda self: 0)
    monkeypatch.setattr(metadata_factory, "read_encryption_key", lambda path: b"x" * 32)
    for method in (
        "recover_interrupted",
        "recover_transactions",
        "prune_operational_receipts",
        "prune_history",
    ):
        monkeypatch.setattr(
            PostgresConsoleRepository,
            method,
            lambda self, *args, **kwargs: None,
        )

    password_file = tmp_path / "metadata-password"
    password_file.write_text("test-metadata-password", encoding="utf-8")
    pi_password_file = tmp_path / "pi-password"
    pi_password_file.write_text("test-pi-password", encoding="utf-8")
    repository_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("SCHEMII_DEPLOYMENT_MODE", "authenticated")
    monkeypatch.setenv("SCHEMII_AUTH_ENABLED", "1")
    monkeypatch.setenv("SCHEMII_SETUP_TOKEN", "test-setup-token")
    monkeypatch.setenv("SCHEMII_TARGET_EGRESS_MODE", "internal-only")
    monkeypatch.setenv(
        "SCHEMII_ALLOWED_TARGET_HOSTS",
        "localhost,127.0.0.1,postgres,demo-postgres,metadata-postgres",
    )
    monkeypatch.setenv("SCHEMII_STORAGE_MODE", "postgresql")
    monkeypatch.setenv(
        "SCHEMII_METADATA_DSN",
        "host=metadata-postgres port=5432 dbname=schemii_test user=schemii_metadata_app",
    )
    monkeypatch.setenv("SCHEMII_METADATA_PASSWORD_FILE", str(password_file))
    monkeypatch.setenv("SCHEMII_METADATA_ENCRYPTION_KEY_FILE", str(tmp_path / "key"))
    monkeypatch.setenv("SCHEMII_CONFIG_FILE", str(repository_root / "dev/schemii.toml"))
    monkeypatch.setenv("SCHEMII_PI_PROTOTYPE_URL", "http://127.0.0.1:4097")
    monkeypatch.setenv("SCHEMII_PI_PASSWORD_FILE", str(pi_password_file))

    application = create_app(runtime_config=RuntimeConfig.from_env())
    document = build_developer_system_document(application)

    assert len(document["bindings"]) > 96
    assert not any(document["analysis"]["truncated"].values())
    assert all(route["journey"]["status"] == "complete" for route in document["routes"])


def test_runtime_binding_tracks_optional_callable_factory_without_hiding_unguarded_calls():
    from schemii.common.auth.service import AuthService
    from schemii.common.metadata.config import MetadataConfig
    from schemii.common.metadata.database import MetadataConnectionFactory
    from schemii.common.source_inspection import SourceControlContext, SourceRegistry

    application = create_app()
    call = ast.parse("self.store.factory()").body[0].value
    guarded = (SourceControlContext("if", "self.store.factory", 1),)
    absent = system_inspection.RuntimeBindingIndex(
        application.state.services, SourceRegistry(),
        application_state=application.state._state,
    )
    assert absent.resolve(call.func, callable_subject=AuthService.audit).resolution == "inactive-runtime-field"
    assert not absent.is_material_unresolved_call(
        call.func, callable_subject=AuthService.audit, contexts=guarded)
    assert absent.is_material_unresolved_call(call.func, callable_subject=AuthService.audit)

    application.state.auth.store.factory = MetadataConnectionFactory(MetadataConfig(
        dsn="host=metadata dbname=schemii", password_file="/run/secrets/password",
        encryption_key_file="/run/secrets/key"))
    connected = system_inspection.RuntimeBindingIndex(
        application.state.services, SourceRegistry(),
        application_state=application.state._state,
    )
    resolved = connected.resolve(call.func, callable_subject=AuthService.audit)
    assert resolved.subject is MetadataConnectionFactory.__call__
    assert resolved.resolution == "runtime-callable-field"


def _installed_state_provider(request):
    raise AssertionError("Inspection must never execute a provider")
    return request.app.state.arbitrary_component


def _aliased_state_provider(request):
    component = request.app.state.arbitrary_component
    return component


def _ambiguous_state_provider(request):
    if request:
        return request.app.state.arbitrary_component
    return request.app.state.services


@pytest.mark.parametrize("expression, method", [
    ("request.app.state.arbitrary_component.settings(owner)", "settings"),
    ("_installed_state_provider(request).settings(owner)", "settings"),
    ("_aliased_state_provider(request).settings(owner)", "settings"),
    ("_installed_state_provider(request).store.list(owner, model)", "list"),
])
def test_runtime_binding_resolves_application_state_receivers_without_executing_helpers(
    expression, method,
):
    from schemii.common.source_inspection import SourceRegistry

    application = create_app()
    component = application.state.schemoo_ai
    index = system_inspection.RuntimeBindingIndex(
        application.state.services, SourceRegistry(),
        application_state={"arbitrary_component": component},
    )
    call = ast.parse(expression).body[0].value
    resolved = index.resolve(call.func, callable_subject=test_runtime_binding_resolves_application_state_receivers_without_executing_helpers)
    owner = component.store if method == "list" else component
    assert resolved.subject is getattr(type(owner), method)
    assert resolved.resolution == "runtime-receiver"


def test_runtime_binding_does_not_guess_unknown_or_ambiguous_state_receivers():
    from schemii.common.source_inspection import SourceRegistry

    application = create_app()
    index = system_inspection.RuntimeBindingIndex(
        application.state.services, SourceRegistry(),
        application_state={"arbitrary_component": application.state.schemoo_ai},
    )
    for expression in (
        "request.app.state.missing.settings(owner)",
        "_ambiguous_state_provider(request).settings(owner)",
        "_installed_state_provider(request).missing.settings(owner)",
    ):
        call = ast.parse(expression).body[0].value
        assert index.resolve(
            call.func, callable_subject=test_runtime_binding_does_not_guess_unknown_or_ambiguous_state_receivers,
        ).subject is None


def test_runtime_binding_does_not_confuse_untyped_cursor_with_installed_ai_service():
    from schemii.common.source_inspection import SourceRegistry

    application = create_app()
    index = system_inspection.RuntimeBindingIndex(
        application.state.services, SourceRegistry(),
        application_state=application.state._state,
    )
    call = ast.parse("cursor.execute(sql)").body[0].value
    assert index.resolve(
        call.func, callable_subject=PsycopgPostgresGateway.validate_column_conversion,
    ).subject is None


def test_system_inspection_with_installed_pi_runtime_resolves_catalog_snapshot_without_io(
    monkeypatch: pytest.MonkeyPatch,
):
    from schemii.common.ai.prototype import PiClient
    from schemii.common.ai.pi import PiRuntime
    from schemii.common.ai.model_catalog import ZenModelCatalog
    from schemii.common.source_inspection import SourceRegistry

    client = PiClient("http://unused.invalid", "runtime-only-pi-secret-9f70")
    monkeypatch.setattr(PiClient, "from_env", classmethod(lambda cls: client))

    def unexpected_io(*args, **kwargs):
        raise AssertionError("Source inspection must not call the model runtime")

    monkeypatch.setattr(client, "call", unexpected_io)
    application = create_app()
    catalog = application.state.ai_model_catalog
    assert isinstance(catalog, ZenModelCatalog)
    monkeypatch.setattr(catalog, "_fetch", unexpected_io)
    index = system_inspection.RuntimeBindingIndex(
        application.state.services, SourceRegistry(),
        application_state=application.state._state,
    )
    expression = ast.parse("self.catalog.snapshot().get('error')").body[0].value
    resolved = index.resolve(expression.func, callable_subject=PiRuntime.status)
    assert resolved.subject is dict.get
    assert resolved.resolution == "literal-return"

    document = build_developer_system_document(application)
    assert not any(document["analysis"]["truncated"].values())
    assert all(route["journey"]["status"] == "complete" for route in document["routes"]), {
        route["id"]: route["journey"]["issues"]
        for route in document["routes"] if route["journey"]["status"] != "complete"
    }
    assert "runtime-only-pi-secret-9f70" not in json.dumps(document)


def test_developer_system_inspection_is_opt_in_and_hidden_from_openapi(
    inspection_http_documents,
) -> None:
    disabled = TestClient(create_app(), base_url="http://localhost")
    enabled = TestClient(
        create_app(developer_inspection=True),
        base_url="http://localhost",
    )

    assert disabled.get("/_developer/system").status_code == 404
    response = enabled.get("/_developer/system")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == inspection_http_documents["documents"]["system"]
    assert "/_developer/system" not in enabled.get("/openapi.json").json()["paths"]


def test_developer_documents_are_derived_once_for_each_application_run(
    inspection_baseline, inspection_rebuilt_baseline,
) -> None:
    first, second = inspection_baseline.run, inspection_rebuilt_baseline
    for expected_count, run in enumerate((first, second), start=1):
        expected = {
            "routes": expected_count,
            "database": expected_count,
            "system": expected_count,
        }
        assert run.construction_derivations == expected
        for responses in run.responses.values():
            for response in responses:
                assert response.status_code == 200
                assert response.derivations == expected
        assert run.snapshot["generation"] == "application-startup"
    for name in ("routes", "database", "system"):
        responses = first.responses[f"/_developer/{name}"]
        assert len(responses) == 2
        assert responses[0].payload["analysis"]["generation"] == "application-startup"
    # Complete canonical documents from distinct real installed apps must agree.
    assert first.snapshot == second.snapshot


def test_system_inspection_preserves_application_route_registration_order(
    inspection_baseline,
) -> None:
    document = inspection_baseline.documents["system"]
    assert tuple(route["id"] for route in document["routes"]) == (
        inspection_baseline.route_order
    )


def test_system_inspection_joins_routes_services_repositories_and_gateway_calls(
    inspection_baseline,
) -> None:
    document = inspection_baseline.documents["system"]
    openapi = inspection_baseline.documents["openapi"]
    expected_route_ids = {
        f"{method}:{path}"
        for path, path_item in openapi["paths"].items()
        for method in path_item
        if method in {"get", "post", "put", "patch", "delete"}
    }

    assert document["schemaVersion"] == 1
    assert document["analysis"]["generation"] == "application-startup"
    assert document["analysis"]["callGraph"] == (
        "recursive-route-and-runtime-calls"
    )
    assert document["analysis"]["controlFlow"] == "static-source-regions"
    assert document["analysis"]["runtimeValues"] == "types-only"
    assert document["analysis"]["truncated"] == {
        "routes": False,
        "callables": False,
        "bindings": False,
        "objects": False,
        "source": False,
    }
    assert {route["id"] for route in document["routes"]} == expected_route_ids

    objects = {item["id"]: item for item in document["objects"]}
    callables = {item["objectId"]: item for item in document["callables"]}

    layout = next(
        route
        for route in document["routes"]
        if route["id"]
        == "put:/api/v1/schemii/workspaces/{workspace_id}/layout"
    )
    layout_calls = callables[layout["endpointObjectId"]]["calls"]
    layout_targets = {
        objects[call["objectId"]]["qualname"]: call for call in layout_calls
    }
    assert "ProductConnectionAccess.use_operation" in layout_targets
    assert "PsycopgPostgresGateway.introspect" in layout_targets
    assert "InMemoryWorkspaceRepository.update_layout" in layout_targets
    assert "with" in {
        context["kind"]
        for context in layout_targets["ProductConnectionAccess.use_operation"]["contexts"]
    }
    assert "finally" in {
        context["kind"]
        for call in callables[
            next(
                object_id
                for object_id, item in objects.items()
                if item["qualname"] == "PsycopgPostgresGateway._catalog_snapshot"
            )
        ]["calls"]
        for context in call["contexts"]
    }
    assert len(layout["implementationDigest"]) == 64

    def direct_targets(object_id: str) -> dict[str, str]:
        return {
            objects[call["objectId"]]["qualname"]: call["objectId"]
            for call in callables[object_id]["calls"]
        }

    endpoints = {
        route["id"]: route["endpointObjectId"] for route in document["routes"]
    }
    delete_route = direct_targets(
        endpoints["delete:/api/v1/connections/{connection_id}"]
    )
    delete_targets = direct_targets(delete_route["ConnectionService.delete"])
    assert {
        "ConnectionService.get",
        "ConnectionService._require_unused",
        "InMemoryConnectionRepository.delete",
    }.issubset(delete_targets)
    get_targets = direct_targets(delete_targets["ConnectionService.get"])
    assert "InMemoryConnectionRepository.get" in get_targets

    guard_id = delete_targets["ConnectionService._require_unused"]
    guard_targets = direct_targets(guard_id)
    assert {
        "InMemoryWorkspaceRepository.count_for_connection",
        "ConnectionInUseError",
    }.issubset(guard_targets)
    # Both products now implement the same dependency protocol. Neither may be
    # silently dropped just because a method name no longer has one candidate.
    assert any(
        target.endswith(".count_for_connection")
        and target != "InMemoryWorkspaceRepository.count_for_connection"
        and objects[target_id]["module"] == "schemii.schemoo.store"
        for target, target_id in guard_targets.items()
    )

    snapshot_route = direct_targets(
        endpoints["delete:/api/v1/admin/schemii-snapshots/{connection_id}"]
    )
    snapshot_targets = direct_targets(
        snapshot_route["ConnectionService.delete_snapshot"]
    )
    assert snapshot_targets["ConnectionService._require_unused"] == guard_id

    model_route = next(route for route in document["routes"] if route["id"] == "get:/api/v1/schemoo/models")
    assert any(objects[call["objectId"]]["qualname"] == "InMemoryModelRepository.list"
        for call in callables[model_route["endpointObjectId"]]["calls"])

    # A request-scoped read must lead to the actual installed service operation.
    prefix = "get:/api/v1/common/query-executions/{execution_id}"
    for suffix, operation, implementation in (
        ("/activity", "activity", "_activity_for"),
        ("/results/{result_id}", "page", "_page"),
        ("/results/{result_id}/export.csv", "export_csv", "_export_csv"),
    ):
        route = next(route for route in document["routes"] if route["id"] == prefix + suffix)
        targets = {objects[node["objectId"]]["qualname"] for node in route["journey"]["nodes"]}
        assert {
            "ConsoleService.read_owned",
            f"_ExecutionRead.{operation}",
            f"ConsoleService.{implementation}",
        } <= targets


def test_system_inspection_derives_runtime_protocol_bindings_without_values() -> None:
    connections = InMemoryConnectionRepository()
    workspaces = InMemoryWorkspaceRepository()
    connections.create(
        "inspection-owner",
        PostgresConnectionCreate(
            name="runtime-only-name-9f70",
            host="runtime-only-host-9f70.internal",
            database="runtime_only_database_9f70",
            username="runtime_only_user_9f70",
            password=SecretStr("runtime-only-secret-9f70"),
        ),
    )
    services = ApplicationServices(
        metadata=MetadataRepositories(connections=connections),
        connections=ConnectionService(connections, (workspaces,)),
        postgres=PsycopgPostgresGateway(),
        workspaces=workspaces,
        designs=InMemoryDesignRepository(),
    )

    document = build_developer_system_document(create_app(services))
    objects = {item["id"]: item for item in document["objects"]}
    bindings = {
        (
            objects[item["ownerObjectId"]]["name"],
            item["attribute"],
        ): (
            {objects[value]["name"] for value in item["contractObjectIds"]},
            {objects[value]["name"] for value in item["implementationObjectIds"]},
        )
        for item in document["bindings"]
    }

    assert bindings[("ConnectionService", "_repository")] == (
        {"ConnectionRepository"},
        {"InMemoryConnectionRepository"},
    )
    assert bindings[("ConnectionService", "_dependency_providers")] == (
        {"ConnectionDependencyProvider"},
        {"InMemoryWorkspaceRepository"},
    )
    assert bindings[("ApplicationServices", "postgres")] == (
        {"PostgresGateway"},
        {"PsycopgPostgresGateway"},
    )

    serialized = json.dumps(document)
    assert "runtime-only-name-9f70" not in serialized
    assert "runtime-only-host-9f70.internal" not in serialized
    assert "runtime_only_database_9f70" not in serialized
    assert "runtime_only_user_9f70" not in serialized
    assert "runtime-only-secret-9f70" not in serialized
    assert '"/home/' not in serialized


def test_every_route_journey_is_derived_from_live_source_relationships(
    inspection_baseline,
) -> None:
    document = inspection_baseline.documents["system"]
    objects = {item["id"]: item for item in document["objects"]}

    assert document["analysis"]["journeyClassification"] == (
        "runtime-bindings-and-source-control-flow"
    )
    assert all(route["journey"]["status"] == "complete" for route in document["routes"]), {
        route["id"]: route["journey"]["issues"]
        for route in document["routes"] if route["journey"]["status"] != "complete"
    }
    for route in document["routes"]:
        journey = route["journey"]
        assert journey["issues"] == ()
        assert {node["key"] for node in journey["nodes"]}
        for node in journey["nodes"]:
            source_object = objects[node["objectId"]]
            assert node["provenance"] == "derived"
            assert node["evidence"]["kind"]
            assert source_object["location"]["path"].startswith("schemii/")
            assert source_object["location"]["definitionLine"] is not None, source_object

    migration_review = next(
        route
        for route in document["routes"]
        if route["id"]
        == "post:/api/v1/schemii/workspaces/{workspace_id}/migration-plans"
    )
    assert "InMemoryDesignRepository.replace" not in {
        objects[node["objectId"]]["qualname"]
        for node in migration_review["journey"]["nodes"]
    }

    create = next(
        route
        for route in document["routes"]
        if route["id"] == "post:/api/v1/connections"
    )
    assert [objects[item]["name"] for item in create["request"]["bodyObjectIds"]] == [
        "PostgresConnectionCreate"
    ]
    assert [objects[item]["name"] for item in create["response"]["objectIds"]] == [
        "PostgresConnectionProfile"
    ]
    assert [
        objects[item]["name"]
        for dependency in create["dependencies"]
        for item in dependency["resultObjectIds"]
    ] == ["Principal"]
    assert "database" not in {node["stage"] for node in create["journey"]["nodes"]}

    test_connection = next(
        route
        for route in document["routes"]
        if route["id"] == "post:/api/v1/connections/{connection_id}/test"
    )
    database_nodes = [
        node
        for node in test_connection["journey"]["nodes"]
        if node["stage"] == "database"
    ]
    assert database_nodes
    assert database_nodes[0]["role"] == "database-call"
    assert database_nodes[0]["evidence"]["kind"] == "installed-postgres-gateway"
    assert any(
        transition["fromStage"] == "api"
        and transition["toStage"] == "database"
        for transition in test_connection["journey"]["transitions"]
    )


def test_system_inspection_derives_data_shapes_and_call_argument_flow(
    inspection_baseline,
) -> None:
    document = inspection_baseline.documents["system"]
    objects = {item["id"]: item for item in document["objects"]}
    callables = {item["objectId"]: item for item in document["callables"]}
    create = next(
        route
        for route in document["routes"]
        if route["id"] == "post:/api/v1/connections"
    )

    handler_signature = callables[create["endpointObjectId"]]["signature"]
    assert [
        (parameter["name"], parameter["annotation"])
        for parameter in handler_signature["parameters"]
    ] == [
        ("body", "PostgresConnectionCreate"),
        ("request", "Request"),
        ("principal", "Principal"),
    ]
    assert handler_signature["returnAnnotation"] == "PostgresConnectionProfile"
    assert [
        objects[object_id]["name"]
        for object_id in handler_signature["returnObjectIds"]
    ] == ["PostgresConnectionProfile"]

    service_call = next(
        call
        for call in callables[create["endpointObjectId"]]["calls"]
        if objects[call["objectId"]]["qualname"] == "ConnectionService.create"
    )
    assert [
        (
            argument["parameter"],
            argument["annotation"],
            argument["expression"],
        )
        for argument in service_call["arguments"]
    ] == [
        ("owner_id", "str", "principal.user_id"),
        ("request", "PostgresConnectionCreate", "body"),
        (
            "authorize",
            "Callable[[Any | None], None] | None",
            "principal.authorize if isinstance(principal, MutationPrincipal) else None",
        ),
    ]
    assert service_call["targetSignature"]["returnAnnotation"] == (
        "PostgresConnectionProfile"
    )
    assert service_call["endLine"] >= service_call["line"]

    shapes = {
        item["name"]: item["dataShape"]
        for item in document["objects"]
        if item["name"]
        in {"Principal", "PostgresConnectionCreate", "PostgresConnectionProfile"}
    }
    assert [field["name"] for field in shapes["Principal"]["fields"]] == [
        "user_id",
        "authentication_source",
    ]
    assert {field["name"] for field in shapes["PostgresConnectionCreate"]["fields"]} >= {
        "host",
        "database",
        "sslMode",
        "connectTimeout",
    }
    assert {
        field["name"] for field in shapes["PostgresConnectionProfile"]["fields"]
    } >= {"id", "revision", "credentialStored", "createdAt", "updatedAt"}

    assert " at 0x" not in json.dumps(document, default=dict)


def test_runtime_return_contract_uses_exact_installed_repository_binding():
    from schemii.common.source_inspection import SourceRegistry
    from schemii.schemii.ai.repository import InMemoryAiRepository
    from schemii.schemii.ai.models import SchemiiTurn

    application = create_app()
    index = system_inspection.RuntimeBindingIndex(
        application.state.services, SourceRegistry(),
        application_state=application.state._state,
    )
    expression = ast.parse("self.get_turn(owner, chat, turn).model_copy(update=changes)").body[0].value
    resolved = index.resolve(expression.func, callable_subject=InMemoryAiRepository.finish_turn)
    assert resolved.subject is SchemiiTurn.model_copy
    assert resolved.resolution == "return-contract"


def test_raw_console_api_map_exposes_routes_and_deferred_execution(inspection_baseline):
    prefix = "/api/v1/schemii/workspaces/{workspace_id}/console/sessions"
    expected = {
        ("get", ""), ("post", ""),
        ("get", "/{session_id}"), ("delete", "/{session_id}"),
        ("get", "/{session_id}/activity"), ("post", "/{session_id}/cancel"),
        ("post", "/{session_id}/executions"),
        ("get", "/{session_id}/executions/{execution_id}"),
        ("post", "/{session_id}/explain"),
        ("post", "/{session_id}/copy/uploads"),
        ("put", "/{session_id}/copy/uploads/{ticket_id}"),
        ("post", "/{session_id}/copy/download"),
        ("post", "/{session_id}/copy/downloads"),
        ("get", "/{session_id}/copy/downloads/{ticket_id}"),
        ("get", "/{session_id}/copy/downloads/{ticket_id}/status"),
    }
    schema = inspection_baseline.documents["openapi"]
    routes = inspection_baseline.documents["routes"]
    exposed = {(route["method"], route["path"]) for route in routes["routes"]}
    for method, suffix in expected:
        assert method in schema["paths"][prefix + suffix]
        assert (method, prefix + suffix) in exposed

    document = inspection_baseline.documents["system"]
    execution = next(route for route in document["routes"]
                     if route["id"] == "post:" + prefix + "/{session_id}/executions")
    assert execution["journey"]["status"] == "complete"
    worker = "python:schemii.schemii.console.raw_session:RawSessionService.run"
    assert worker in {node["objectId"] for node in execution["journey"]["nodes"]}
    endpoint = next(item for item in document["callables"] if item["objectId"] == execution["endpointObjectId"])
    deferred = next(call for call in endpoint["calls"] if call["objectId"] == worker)
    assert deferred["resolution"] == "background-task"
    assert any(
        parameter["name"] == "check_session" and parameter["kind"] == "keyword_only"
        for parameter in deferred["targetSignature"]["parameters"]
    )
    assert [
        (argument["parameter"], argument["kind"], argument["expression"])
        for argument in deferred["arguments"]
    ] == [
        ("session", "positional", "session"),
        ("execution", "positional", "execution"),
        ("body", "positional", "body"),
        ("check_session", "keyword", "worker_session_check(request, principal.user_id)"),
    ]
    assert not any(document["analysis"]["truncated"].values())
