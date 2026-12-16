"""Exercise approved Schemoo actions through the real catalog, store and console."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import (
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
)
from schemii.common.connections.operations import TargetOperation as Op
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import InMemoryConnectionRepository
from schemii.common.postgres.adapter import PostgresAdapter
from schemii.common.postgres.models import PostgresColumn
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.schemii.console.repository import InMemoryConsoleRepository
from schemii.schemii.console.service import ConsoleService
from schemii.schemoo import ai_tools, routes
from schemii.schemoo.catalog import ModelCatalogs
from schemii.schemoo.models import ModelCreate, ModelUpdate, PreviewCreate
from schemii.schemoo.store import InMemoryModelRepository
from test_console import ConsolePostgresGateway

OWNER = "author"
RULES = {
    "root": "people",
    "nodes": [{"id": "people", "table": "people", "label": "People"}],
}
EXPLORE = {"root": "people", "fields": [{"table": "people", "column": "id"}]}
QUERIES = [
    "execute_model",
    "explain_model",
    "analyze_model",
    "parameter_values",
    "domain_values",
]
EDITS = ["update_model", "patch_model"]


@pytest.fixture
def source():
    connections = ConnectionService(InMemoryConnectionRepository(), ())
    profile = connections.create(
        OWNER,
        PostgresConnectionCreate(
            name="Sales", database="warehouse", host="original", username="reader"
        ),
    )
    gateway = ConsolePostgresGateway()
    column = PostgresColumn(name="id", ordinal=1, data_type="integer", nullable=False)
    gateway.introspect = Mock(
        return_value=SimpleNamespace(
            tables=[SimpleNamespace(name="people", columns=[column])],
            relationships=[],
            fingerprint="native",
        )
    )
    services = SimpleNamespace(
        connections=connections,
        models=InMemoryModelRepository(),
        model_catalogs=ModelCatalogs(),
        postgres=gateway,
        console=ConsoleService(
            repository=InMemoryConsoleRepository(),
            connection_access=connections.for_product("schemii"),
            postgres=gateway,
            workspaces=None,
        ),
    )
    model = services.models.create(
        OWNER,
        ModelCreate(
            name="People",
            connection_id=profile.id,
            database=profile.database,
            namespace="public",
            definition={
                **RULES,
                "scopes": [
                    {
                        "id": "scope",
                        "kind": "required",
                        "requirement": "optional",
                        "alternatives": [
                            {
                                "id": "alternative",
                                "inputs": [{"id": "parameter", "type": "integer"}],
                                "conditions": [
                                    {
                                        "table": "people",
                                        "column": "id",
                                        "parameterId": "parameter",
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
            catalog_fingerprint="native",
        ),
    )
    return services, model


def action(name):
    args = {"expectedRevision": 1}
    if name in EDITS:
        args["name"] = "Edited"
        if name == "update_model":
            args.update(definition=RULES, catalogFingerprint="untrusted")
    elif name == "duplicate_model":
        args.update(name="Copy", expectedLayoutRevision=1, expectedExploreRevision=1)
    elif name == "domain_values":
        args.update(definition=RULES, domain={"nodeId": "people", "column": "id"})
    elif name == "parameter_values":
        args.update(
            scopeId="scope", alternativeId="alternative", parameterId="parameter"
        )
    else:
        args["explore"] = EXPLORE
    return {"operation": name, "args": args}


def rename(services, model):
    services.connections.update(
        OWNER,
        model.connection_id,
        PostgresConnectionUpdate(expected_revision=1, name="Changed"),
    )


@pytest.mark.parametrize(
    "name", [*EDITS, "duplicate_model", "validate_model", "plan_model", *QUERIES]
)
def test_second_model_read_cannot_switch_approved_revision(source, monkeypatch, name):
    services, model = source
    request = action(name)
    approved = ai_tools.target_binding(services, OWNER, model.id, None, request)
    original = services.models.get
    reads = 0

    def get(*args):
        nonlocal reads
        reads += 1
        if reads == 2:
            rename(services, model)
        return original(*args)

    monkeypatch.setattr(services.models, "get", get)
    with pytest.raises(ApiProblem) as denied:
        ai_tools.execute_action(services, OWNER, model.id, request, expected=approved)
    services.postgres.introspect.assert_not_called()
    assert not services.postgres.executed
    assert denied.value.code == "model_source_changed"
    assert original(OWNER, model.id) == model
    assert len(services.models.list(OWNER)) == 1


def disable(monkeypatch, operation):
    monkeypatch.setattr(
        PostgresAdapter, "operations", PostgresAdapter.operations - {operation}
    )


@pytest.mark.parametrize("name", EDITS + ["plan_model", "execute_model"])
@pytest.mark.parametrize("operation", [Op.AI_READ, Op.MODEL_READ, Op.INSPECT_CATALOG])
def test_credential_wait_rechecks_action_before_catalog(
    source, monkeypatch, name, operation
):
    services, model = source
    repository = services.connections._repository
    resolve = repository.resolve

    def revoke(*args):
        target = resolve(*args)
        disable(monkeypatch, operation)
        return target

    monkeypatch.setattr(repository, "resolve", revoke)
    with pytest.raises(ApiProblem) as denied:
        ai_tools.execute_action(services, OWNER, model.id, action(name))
    assert denied.value.code == "target_operation_unsupported"
    services.postgres.introspect.assert_not_called()
    assert not services.postgres.executed
    assert services.models.get(OWNER, model.id) == model


@pytest.mark.parametrize("name", EDITS + ["validate_model", "execute_model"])
@pytest.mark.parametrize("change", ["identity", "permission"])
def test_source_changes_during_catalog_cannot_escape(source, monkeypatch, name, change):
    services, model = source

    def revoke(*args):
        if change == "identity":
            rename(services, model)
        else:
            disable(monkeypatch, Op.AI_READ)
        return services.postgres.introspect.return_value

    services.postgres.introspect.side_effect = revoke
    with pytest.raises(ApiProblem) as denied:
        ai_tools.execute_action(services, OWNER, model.id, action(name))
    assert denied.value.code == (
        "model_source_changed"
        if change == "identity"
        else "target_operation_unsupported"
    )
    services.postgres.introspect.assert_called_once()
    assert services.postgres.introspect.call_args.args[0].revision == 1
    assert not services.postgres.executed
    assert services.models.get(OWNER, model.id) == model


@pytest.mark.parametrize(
    "name",
    [
        *EDITS,
        "duplicate_model",
        "update_layout",
        "update_explore",
        "delete_model",
        "create_preview",
        "update_preview",
        "delete_preview",
    ],
)
@pytest.mark.parametrize("change", ["revision", "permission"])
def test_repository_rechecks_before_mutation(source, monkeypatch, name, change):
    services, model = source
    preview = services.models.create_preview(
        OWNER, model.id, PreviewCreate(name="First", explore=EXPLORE)
    )
    request = action(name)
    args = request["args"]
    if name == "update_layout":
        args.pop("explore")
        args["layout"] = {"positions": []}
    if name == "create_preview":
        args.pop("expectedRevision")
        args["name"] = "Second"
    if name == "update_preview":
        args.update(name="Changed", previewId=preview.id)
    if name in {"delete_preview", "delete_model"}:
        args.pop("explore")
        if name == "delete_preview":
            args["previewId"] = preview.id
    method = {
        "update_model": "update",
        "patch_model": "update",
        "duplicate_model": "duplicate",
        "delete_model": "delete",
    }.get(name, name)
    original = getattr(services.models, method)

    def wait_then_save(*args, **kwargs):
        if change == "revision":
            rename(services, model)
        else:
            disable(monkeypatch, Op.AI_READ)
        return original(*args, **kwargs)

    monkeypatch.setattr(services.models, method, wait_then_save)
    with pytest.raises(ApiProblem) as denied:
        ai_tools.execute_action(services, OWNER, model.id, request)
    assert denied.value.code == (
        "model_source_changed"
        if change == "revision"
        else "target_operation_unsupported"
    )
    assert services.models.get(OWNER, model.id) == model
    assert services.models.list_previews(OWNER, model.id) == [preview]
    assert len(services.models.list(OWNER)) == 1
    assert services.postgres.introspect.call_count == int(name in EDITS)


@pytest.mark.parametrize("name", QUERIES)
def test_query_runs_once_and_leaves_its_receipt_available(source, name):
    services, model = source
    receipt = ai_tools.execute_action(services, OWNER, model.id, action(name))[
        "execution"
    ]
    assert receipt["status"] == "succeeded"
    assert len(services.postgres.executed) == 1
    services.postgres.introspect.assert_called_once()
    read = services.console.read_owned(OWNER, receipt["id"], services.connections)
    assert read.binding.identity.profile_id == model.connection_id
    assert read.binding.identity.revision == 1
    assert read.execution.results[0].id == receipt["results"][0]["id"]


@pytest.mark.parametrize("boundary", ["reserve", "claim", "publish_backend"])
@pytest.mark.parametrize("name", ["execute_model", "analyze_model"])
def test_console_rechecks_after_waits_before_target_sql(
    source, monkeypatch, boundary, name
):
    services, model = source
    repo = services.console._repository
    original = getattr(repo, boundary)
    calls = []

    def revoke(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(result)
        disable(monkeypatch, Op.AI_READ if name == "execute_model" else Op.MODEL_READ)
        return result

    monkeypatch.setattr(repo, boundary, revoke)
    with pytest.raises(ApiProblem) as denied:
        ai_tools.execute_action(services, OWNER, model.id, action(name))
    assert denied.value.code == "target_operation_unsupported"
    assert len(calls) == 1
    assert not services.postgres.executed
    assert not services.console._transient_results
    if boundary == "reserve":
        assert (
            services.console.get_owned(OWNER, calls[0].execution.id).status
            == "cancelled"
        )


@pytest.mark.parametrize("failure", ["grant", "receipt"])
def test_failed_delivery_retires_only_this_query(source, monkeypatch, failure):
    services, model = source
    peer = ai_tools.execute_action(services, OWNER, model.id, action("execute_model"))[
        "execution"
    ]
    get = services.console.get_owned

    def interrupt(*args):
        receipt = get(*args)
        if failure == "receipt":
            raise ConsoleServiceError(503, "unavailable", "Receipt unavailable")
        disable(monkeypatch, Op.AI_READ)
        return receipt

    monkeypatch.setattr(services.console, "get_owned", interrupt)
    with pytest.raises(ApiProblem) as denied:
        ai_tools.execute_action(services, OWNER, model.id, action("execute_model"))
    assert denied.value.code == (
        "unavailable" if failure == "receipt" else "target_operation_unsupported"
    )
    assert len(services.postgres.executed) == 2
    assert set(services.console._transient_results) == {peer["results"][0]["id"]}


def test_user_save_keeps_ordinary_permissions(source, monkeypatch):
    services, model = source
    disable(monkeypatch, Op.AI_READ)
    with pytest.raises(ApiProblem):
        ai_tools.execute_action(services, OWNER, model.id, action("update_model"))
    services.postgres.introspect.assert_not_called()
    saved = routes.replace_model_definition(
        routes.authoring_services(services),
        OWNER,
        model.id,
        ModelUpdate(
            expected_revision=1,
            name="Edited",
            definition=RULES,
            catalog_fingerprint="native",
        ),
    )
    assert saved.revision == 2 and saved.catalog_fingerprint == "native"
    services.postgres.introspect.assert_called_once()


def test_wrong_product_receipt_leaves_the_original_result_available(source):
    services, model = source
    receipt = services.console.reserve_read_target(
        OWNER,
        connection_id=model.connection_id,
        database=model.database,
        namespace=model.namespace,
        statements=["SELECT 1"],
        console_id="con_" + "1" * 32,
    )
    services.console.run(OWNER, receipt.id)
    request = {"operation": "get_execution", "args": {"executionId": receipt.id}}
    with pytest.raises(ApiProblem) as denied:
        ai_tools.execute_action(services, OWNER, model.id, request)
    original = services.console.read_owned(OWNER, receipt.id, services.connections)
    assert original.execution.results[0].id in services.console._transient_results
    assert denied.value.code == "ai_source_mismatch"


def test_result_fetch_wait_rechecks_assistant_before_fetch(source, monkeypatch):
    from contextlib import contextmanager
    from test_console import RetainedReadGateway

    services, model = source
    gateway = RetainedReadGateway()
    services.console._postgres = gateway
    receipt = ai_tools.execute_action(
        services, OWNER, model.id, action("execute_model")
    )["execution"]
    active = services.console._active_read_sessions[receipt["id"]]
    active.postgres.page = Mock(return_value=())

    @contextmanager
    def wait():
        disable(monkeypatch, Op.AI_READ)
        yield

    active.fetch_lock = wait()
    request = {
        "operation": "get_result_page",
        "args": {"executionId": receipt["id"], "resultId": receipt["results"][0]["id"]},
    }
    with pytest.raises(ApiProblem) as denied:
        ai_tools.execute_action(services, OWNER, model.id, request)
    active.postgres.page.assert_not_called()
    assert denied.value.code == "target_operation_unsupported"


@pytest.mark.parametrize("name", [*EDITS, "execute_model"])
def test_identical_catalog_cannot_substitute_another_generation(
    source, monkeypatch, name
):
    from dataclasses import replace

    services, model = source
    original = PostgresAdapter.identity_for
    resolve = services.connections.backends.resolve

    def change_generation(*args):
        target = resolve(*args)

        def changed(profile):
            identity = original(profile)
            return replace(identity, resource=replace(identity.resource, generation=2))

        monkeypatch.setattr(PostgresAdapter, "identity_for", staticmethod(changed))
        return target

    monkeypatch.setattr(services.connections.backends, "resolve", change_generation)
    with pytest.raises(ApiProblem) as denied:
        ai_tools.execute_action(services, OWNER, model.id, action(name))
    assert denied.value.code == "model_source_changed"
    services.postgres.introspect.assert_not_called()
    assert not services.postgres.executed
    assert services.models.get(OWNER, model.id) == model


@pytest.mark.parametrize("field", ["approval", "assistantTarget", "expected"])
def test_internal_approval_is_not_a_wire_argument(field):
    from pydantic import ValidationError

    request = action("update_model")
    request["args"][field] = {}
    with pytest.raises(ValidationError):
        ai_tools.validate_action(request)
    with pytest.raises(ValidationError):
        ModelUpdate.model_validate(request["args"])
