"""Managed profiles bind product access to an exact, revocable database identity."""

import pytest

from schemii.common.auth.service import AuthService
from schemii.common.connections.models import PostgresConnectionCreate, SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import ConnectionNotFoundError, InMemoryConnectionRepository
from schemii.schemoo.models import ModelCreate
from schemii.schemoo.store import InMemoryModelRepository


def _user(identifier):
    return dict(id=identifier, username=identifier, display_name=identifier,
                password_hash="unused", is_admin=False, disabled=False)


def test_picker_keeps_private_precedence_and_requires_one_authoring_role(monkeypatch):
    auth = AuthService(enabled=True, setup_token="unused")
    connections = ConnectionService(InMemoryConnectionRepository(), ())
    connections.set_authority(auth)
    picker = connections.for_product("schemer")
    request = PostgresConnectionCreate(
        name="Private", host="localhost", database="reports", username="reader", password="unused")
    personal = connections.create("reader", request)
    with monkeypatch.context() as patch:
        patch.setattr("schemii.common.connections.store.secrets.token_hex", lambda _: personal.id[3:])
        shadowed = connections.create_schemii_owned(request)
    shared = connections.create_schemii_owned(request.model_copy(update={"name": "alpha"}))
    viewer_only = connections.create_schemii_owned(request)

    def grant(profile, allow=True):
        return dict(owner_id=profile.owner_id, connection_id=profile.id, allow_authoring=allow)

    with auth.store.transaction(write=True) as state:
        state["users"]["reader"] = _user("reader")
        state["roles"]["viewer"] = dict(
            id="viewer", user_ids=["reader"], capabilities=["schemer:access"],
            connections=[grant(viewer_only), grant(shared)])
        for role in ("author", "duplicate"):
            state["roles"][role] = dict(
                id=role, user_ids=["reader"], capabilities=["schemer:access", "schemer:author"],
                connections=[grant(shared), grant(shadowed), grant(viewer_only, allow=False)])

    assert picker.list("reader") == [shared, personal]
    with auth.store.transaction(write=True) as state:
        for role in ("author", "duplicate"):
            state["roles"][role]["connections"].clear()
    assert picker.list("reader") == [personal]
    with auth.store.transaction(write=True) as state:
        state["users"]["reader"]["disabled"] = True
    with pytest.raises(ConnectionNotFoundError):
        picker.list("reader")


@pytest.mark.parametrize("change", ["none", "grant", "product", "disabled", "revision"])
def test_queued_use_rechecks_access_to_the_original_profile(monkeypatch, change):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event
    from schemii.common.connections.models import PostgresConnectionUpdate
    from tests.test_schemii_managed_background_connections import _application

    app, auth, profile, _, _ = _application()
    connections = app.state.services.connections
    access = connections.for_product("schemii")
    queued = Event()
    dispatched = []
    use = connections.use

    @contextmanager
    def waiting(owner, identifier):
        # The worker selected its owner and must now wait on the real use lock.
        queued.set()
        with use(owner, identifier) as target:
            yield target

    def worker():
        with access.use("reader", profile.id) as target:
            dispatched.append((target.owner_id, target.revision))

    monkeypatch.setattr(connections, "use", waiting)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with use(SCHEMII_CONNECTION_OWNER_ID, profile.id):
            future = pool.submit(worker)
            assert queued.wait(2)
            if change == "revision":
                connections.update_schemii_owned(profile.id, PostgresConnectionUpdate(
                    expected_revision=profile.revision, name="Replacement"))
            elif change != "none":
                with auth.store.transaction(write=True) as state:
                    if change == "disabled":
                        state["users"]["reader"]["disabled"] = True
                    elif change == "product":
                        state["roles"]["readers"]["capabilities"] = ["schemoo:access"]
                    else:
                        state["roles"]["readers"]["connections"] = []
        if change == "none":
            future.result(timeout=2)
            assert dispatched == [(SCHEMII_CONNECTION_OWNER_ID, profile.revision)]
        else:
            with pytest.raises(ConnectionNotFoundError):
                future.result(timeout=2)
            assert dispatched == []


def test_managed_profile_is_product_scoped_and_revoked_without_moving_credential():
    auth = AuthService(enabled=True, setup_token="unused")
    repository = InMemoryConnectionRepository()
    connections = ConnectionService(repository, ())
    connections.set_authority(auth)
    profile = connections.create_schemii_owned(PostgresConnectionCreate(
        name="Organization", host="localhost", database="organization",
        username="readonly", password="sample-password"))
    west = connections.create_schemii_owned(PostgresConnectionCreate(
        name="West rows", host="localhost", database="organization",
        username="west_reader", password="west-password"))
    with auth.store.transaction(write=True) as state:
        state["users"]["friend"] = _user("friend")
        state["roles"]["modelers"] = dict(
            id="modelers", name="Modelers", capabilities=["schemoo:access"],
            user_ids=["friend"], dashboards=[], connections=[dict(
                owner_id=SCHEMII_CONNECTION_OWNER_ID, connection_id=item.id,
                allow_authoring=True) for item in (profile, west)])

    modeling = connections.for_product("schemoo")
    assert [(item.id, item.owner_id) for item in modeling.list("friend")] == [
        (profile.id, SCHEMII_CONNECTION_OWNER_ID),
        (west.id, SCHEMII_CONNECTION_OWNER_ID)]
    assert modeling.get("friend", profile.id).owner_id == SCHEMII_CONNECTION_OWNER_ID
    with modeling.use("friend", profile.id) as resolved:
        assert resolved.owner_id == SCHEMII_CONNECTION_OWNER_ID
        assert resolved.ownership == "schemii"
        assert resolved.password.get_secret_value() == "sample-password"
    with modeling.use("friend", west.id) as resolved:
        assert resolved.username == "west_reader"
        assert resolved.password.get_secret_value() == "west-password"
    with pytest.raises(ConnectionNotFoundError):
        connections.for_product("schemii").get("friend", profile.id)
    with pytest.raises(ConnectionNotFoundError):
        connections.get("friend", profile.id)

    models = InMemoryModelRepository()
    saved = models.create("friend", ModelCreate(
        name="Shared source", connection_id=profile.id, database="organization",
        namespace="public"), connection_owner_id=SCHEMII_CONNECTION_OWNER_ID)
    assert saved.owner_id == "friend" and saved.connection_owner_id == SCHEMII_CONNECTION_OWNER_ID
    assert models.count_for_connection(SCHEMII_CONNECTION_OWNER_ID, profile.id) == 1
    assert models.count_for_connection("friend", profile.id) == 0

    with auth.store.transaction(write=True) as state:
        state["roles"]["modelers"]["connections"] = []
    assert modeling.list("friend") == []
    with pytest.raises(ConnectionNotFoundError):
        with modeling.use("friend", profile.id):
            pass


def test_personal_profile_needs_only_app_capability_and_remains_private():
    auth = AuthService(enabled=True, setup_token="unused")
    connections = ConnectionService(InMemoryConnectionRepository(), ())
    connections.set_authority(auth)
    personal = connections.create("friend", PostgresConnectionCreate(
        name="My database", host="localhost", database="organization",
        username="writer", password="personal-password"))
    with auth.store.transaction(write=True) as state:
        state["users"]["friend"] = _user("friend")
        state["users"]["other"] = _user("other")
        state["roles"]["modelers"] = dict(
            id="modelers", name="Modelers", capabilities=["schemoo:access"],
            user_ids=["friend", "other"], dashboards=[], connections=[])

    modeling = connections.for_product("schemoo")
    assert [(item.id, item.ownership) for item in modeling.list("friend")] == [
        (personal.id, "user")]
    with modeling.use("friend", personal.id) as resolved:
        assert resolved.owner_id == "friend"
        assert resolved.password.get_secret_value() == "personal-password"
    with pytest.raises(ConnectionNotFoundError):
        modeling.get("other", personal.id)
    with pytest.raises(ConnectionNotFoundError):
        connections.for_product("schemii").get("friend", personal.id)
    with auth.store.transaction(write=True) as state:
        state["roles"]["modelers"]["capabilities"] = []
    with pytest.raises(ConnectionNotFoundError):
        modeling.get("friend", personal.id)


def test_legacy_human_owned_role_grant_is_stored_but_not_executable():
    auth = AuthService(enabled=True, setup_token="unused")
    connections = ConnectionService(InMemoryConnectionRepository(), ())
    connections.set_authority(auth)
    personal = connections.create("former_admin", PostgresConnectionCreate(
        name="Legacy", host="localhost", database="organization",
        username="readonly", password="private-password"))
    with auth.store.transaction(write=True) as state:
        state["users"]["former_admin"] = _user("former_admin")
        state["users"]["friend"] = _user("friend")
        state["roles"]["legacy"] = dict(
            id="legacy", name="Legacy", capabilities=["schemii:access"],
            user_ids=["friend"], dashboards=[], connections=[dict(
                owner_id="former_admin", connection_id=personal.id, allow_authoring=True)])

    assert auth.connection_access("friend", personal.id, "schemii") is None
    assert auth.connection_grants("friend") == []
    assert connections.for_product("schemii").list("friend") == []
    with pytest.raises(ConnectionNotFoundError):
        connections.for_product("schemii").get("friend", personal.id)


def managed_export(product, postgres=None):
    from tests.test_console import ConsolePostgresGateway, console_client
    from schemii.common.postgres.console.models import ConsoleExecutionCreate
    from schemii.schemii.workspaces.models import WorkspaceCreateRecord

    api, _ = console_client(postgres or ConsolePostgresGateway())
    services = api.app.state.services
    profile = services.connections.create_schemii_owned(PostgresConnectionCreate(
        name="Managed export", host="localhost", database="analytics",
        username="reader", password="synthetic-test-password"))
    auth = AuthService(enabled=True, setup_token="synthetic-test-token")
    services.connections.set_authority(auth)
    with auth.store.transaction(write=True) as state:
        state["users"]["friend"] = _user("friend")
        state["roles"]["readers"] = dict(id="readers", name="Readers",
            capabilities=[f"{product}:access"], user_ids=["friend"], dashboards=[],
            connections=[dict(owner_id=SCHEMII_CONNECTION_OWNER_ID,
                connection_id=profile.id, allow_authoring=True)])
    service = services.console
    access = services.connections.for_product(product)
    if product == "schemii":
        workspace = services.workspaces.create("friend", WorkspaceCreateRecord(
            name="Managed export", connection_id=profile.id,
            connection_owner_id=SCHEMII_CONNECTION_OWNER_ID,
            database="analytics", namespace="public"))
        receipt = service.reserve("friend", workspace.id, ConsoleExecutionCreate(
            console_id="con_" + "1" * 32, expected_workspace_revision=workspace.revision,
            expected_settings_revision=1, mode="managed_read", statements=["SELECT 1"]))
    else:
        receipt = service.reserve_read_target("friend", connection_id=profile.id,
            database="analytics", namespace="public", console_id="con_" + "1" * 32,
            statements=["SELECT 1"], connection_access=access)
    service.run("friend", receipt.id, connection_access=access)
    receipt = service.get_owned("friend", receipt.id)
    assert receipt.status == "succeeded"
    return api, auth, service, access, profile, receipt, receipt.results[0].id


@pytest.mark.parametrize("product", ["schemii", "schemoo"])
def test_common_reads_load_one_owned_receipt_and_recheck_access_before_advancing(product, monkeypatch):
    from unittest.mock import Mock
    from schemii.common.metadata.models import Principal, get_current_principal

    api, auth, service, _, _, receipt, result_id = managed_export(product)
    api.app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id="friend", authentication_source="local_prototype")
    repository = service._repository
    lookup = Mock(wraps=repository.get)
    monkeypatch.setattr(repository, "get", lookup)
    base = f"/api/v1/common/query-executions/{receipt.id}"
    page = f"{base}/results/{result_id}"

    def read(path, status=200, **params):
        lookup.reset_mock()
        response = api.get(path, params=params)
        assert response.status_code == status
        lookup.assert_called_once_with("friend", receipt.id)
        return response.json()

    assert read(base)["status"] == "succeeded"
    assert read(base + "/activity")["executionId"] == receipt.id
    cursor = read(page)["nextCursor"]
    with auth.store.transaction(write=True) as state:
        grants = state["roles"]["readers"]["connections"]
        state["roles"]["readers"]["connections"] = []
    assert read(page, 403, cursor=cursor)["error"]["code"] == "console_connection_revoked"
    with auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["connections"] = grants
    assert read(page, cursor=cursor)["rows"] == [[i] for i in range(100, 105)]
    assert read(page, 410, cursor=cursor)["error"]["code"] == "console_result_gone"


@pytest.mark.parametrize(("product", "route"), [
    ("schemii", "service"), ("schemoo", "service"),
    ("schemii", "common"), ("schemoo", "common"), ("schemii", "legacy"),
])
def test_csv_export_rechecks_managed_connection_grant_before_reserving_a_lease(product, route):
    from types import SimpleNamespace
    from schemii.common.api.errors import ApiProblem
    from schemii.common.query_executions.errors import ConsoleServiceError
    from schemii.common.query_executions.routes import export_result
    from schemii.schemii.console.routes import export_console_result_csv

    api, auth, service, access, _, receipt, result_id = managed_export(product)
    with auth.store.transaction(write=True) as state:
        state["roles"]["readers"]["connections"] = []
    with pytest.raises((ConsoleServiceError, ApiProblem)) as caught:
        if route == "service":
            service.export_csv("friend", receipt.workspace_id, receipt.id, result_id,
                connection_access=access)
        elif route == "legacy":
            export_console_result_csv(receipt.workspace_id, receipt.id, result_id,
                SimpleNamespace(app=api.app), SimpleNamespace(user_id="friend"))
        else:
            export_result(receipt.id, result_id,
                SimpleNamespace(app=api.app), SimpleNamespace(user_id="friend"))
    assert caught.value.code == "console_connection_revoked"
    assert service._transient_results[result_id].active_exports == 0


@pytest.mark.parametrize("product", ["schemii", "schemoo"])
@pytest.mark.parametrize("change", ["grant", "capability", "revision"])
def test_csv_export_stops_before_next_batch_after_authority_changes(product, change):
    from schemii.common.connections.models import PostgresConnectionUpdate
    from schemii.common.query_executions.errors import ConsoleServiceError

    api, auth, service, access, profile, receipt, result_id = managed_export(product)
    stream = service.export_csv("friend", receipt.workspace_id, receipt.id, result_id,
        connection_access=access)
    assert next(stream) == b"value\r\n"
    if change == "revision":
        api.app.state.services.connections.update_schemii_owned(profile.id,
            PostgresConnectionUpdate(expected_revision=profile.revision, name="Revised profile"))
    else:
        with auth.store.transaction(write=True) as state:
            state["roles"]["readers"]["connections" if change == "grant" else "capabilities"] = []
    with pytest.raises(ConsoleServiceError) as caught:
        next(stream)
    assert caught.value.code == ("console_target_changed" if change == "revision" else "console_connection_revoked")
    assert service._transient_results[result_id].active_exports == 0
    stream.close()
    assert service._transient_results[result_id].active_exports == 0


@pytest.mark.parametrize("product", ["schemii", "schemoo"])
def test_common_csv_export_retains_the_originating_product_authority(product):
    import asyncio
    from types import SimpleNamespace
    from schemii.common.query_executions.routes import export_result

    api, _, service, _, _, receipt, result_id = managed_export(product)
    response = export_result(receipt.id, result_id,
        SimpleNamespace(app=api.app), SimpleNamespace(user_id="friend"))

    async def consume():
        rows = [chunk async for chunk in response.body_iterator]
        return b"".join(rows)

    assert asyncio.run(consume()).startswith(b"value\r\n0\r\n1\r\n")
    assert service._transient_results[result_id].active_exports == 0


@pytest.mark.parametrize("product", ["schemii", "schemoo"])
def test_csv_export_checks_revocation_after_database_fetch_before_emitting_rows(product):
    from tests.test_console import RetainedReadGateway
    from schemii.common.query_executions.errors import ConsoleServiceError

    gateway = RetainedReadGateway()
    _, auth, service, access, _, receipt, result_id = managed_export(product, gateway)
    stream = service.export_csv("friend", receipt.workspace_id, receipt.id, result_id,
        connection_access=access)
    assert next(stream) == b"value\r\n"

    def fetch(*args):
        with auth.store.transaction(write=True) as state:
            state["roles"]["readers"]["connections"] = []
        return ((99,),)

    gateway.sessions[0].export_page = fetch
    with pytest.raises(ConsoleServiceError) as caught:
        next(stream)
    assert caught.value.code == "console_connection_revoked"
    assert service._transient_results[result_id].active_exports == 0
    assert not gateway.sessions[0].cancelled.is_set()
    service.close_result("friend", receipt.workspace_id, receipt.id, result_id)
    assert gateway.sessions[0].closed


def test_provisioner_assigns_managed_developer_login_without_copying_credential():
    from tests.test_console import console_client
    from schemii.common.auth.service import COOKIE

    api, _ = console_client()
    services = api.app.state.services
    auth = AuthService(enabled=True, setup_token="writer-setup")
    api.app.state.auth = auth
    services.connections.set_authority(auth)
    # Use HTTPS origin/cookies through the real assembled administration routes.
    from fastapi.testclient import TestClient
    with TestClient(api.app, base_url="https://localhost:8001",
                    headers={"Origin": "https://localhost:8001"}) as client:
        assert client.post("/api/v1/auth/setup", json={
            "setup_token": "writer-setup", "username": "provisioner",
            "display_name": "Provisioner", "password": "provisioner-password",
        }).status_code == 200
        response = client.post("/api/v1/admin/schemii-connections", json={
            "name": "Scoped developer", "host": "localhost", "database": "analytics",
            "username": "scoped_writer", "password": "managed-writer-secret",
        })
        assert response.status_code == 201
        profile = response.json()
        assert profile["ownership"] == "schemii"
        assert "managed-writer-secret" not in response.text
        assert "password" not in profile
        user = client.post("/api/v1/admin/accounts", json={
            "username": "developer", "display_name": "Developer", "password": "developer-password",
        }).json()
        role = client.post("/api/v1/admin/roles", json={
            "name": "Scoped developers", "capabilities": ["schemii:access"],
            "user_ids": [user["id"]], "connections": [{
                "owner_id": profile["ownerId"], "connection_id": profile["id"], "allow_authoring": True,
            }],
        })
        assert role.status_code == 201
        provisioner_cookie = client.cookies.get(COOKIE)
        client.cookies.clear()
        assert client.post("/api/v1/auth/login", json={
            "username": "developer", "password": "developer-password",
        }).status_code == 200
        visible = client.get("/api/v1/connections")
        assert [item["id"] for item in visible.json()["connections"]] == [profile["id"]]
        assert "managed-writer-secret" not in visible.text
        assert services.connections.list(user["id"]) == []
        for path in ("/api/v1/admin/schemii-connections", "/api/v1/schemoo/models", "/api/v1/schemer/dashboards"):
            assert client.get(path).status_code == 403
        with services.connections.for_product("schemii").use(user["id"], profile["id"]) as selected:
            assert selected.username == "scoped_writer"
            assert selected.password.get_secret_value() == "managed-writer-secret"
        client.cookies.clear()
        client.cookies.set(COOKIE, provisioner_cookie)
        assert client.delete("/api/v1/admin/roles/" + role.json()["id"]).status_code == 204
        with pytest.raises(ConnectionNotFoundError):
            services.connections.for_product("schemii").get(user["id"], profile["id"])
