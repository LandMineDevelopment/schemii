from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import io
import json
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.ai.instance_provider_store import MemoryInstanceAiProviderStore
from schemii.common.ai.credential_store import MemoryAiCredentialStore
from schemii.common.ai.pi import PiError, PiRuntime
from schemii.common.ai.routes import admin_router, router, shared_codex_router
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.connections.models import PostgresConnectionCreate, SCHEMII_CONNECTION_OWNER_ID
from schemii.common.api.errors import install_api_error_handlers
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.auth.service import AuthService
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import InMemoryConnectionRepository


class Auth(AuthService):
    def __init__(self):
        super().__init__(enabled=True, setup_token="unused")
        self.events = []
        self.admin_id = "admin"
        self.store.state["users"] = {
            user: dict(id=user, username=user, display_name=user, is_admin=user == "admin",
                       disabled=False, password_hash="unused") for user in ("admin", "alice")}
        self.roles = self.store.state["roles"]
        self.roles["alice-app"] = dict(id="alice-app", name="Alice app", user_ids=["alice"],
                                        capabilities=["schemii:access"], connections=[], dashboards=[])

    def is_admin(self, user_id):
        return user_id == self.admin_id

    def audit(self, *event):
        self.events.append(event)


def _connections(auth):
    connections = ConnectionService(InMemoryConnectionRepository(), ())
    connections.set_authority(auth)
    return connections


PERSONAL_KEY = "/api/v1/ai/credentials/openai"


@pytest.fixture
def personal_key():
    app = FastAPI()
    app.include_router(router)
    install_api_error_handlers(app)
    store = MemoryAiCredentialStore()
    calls = []

    def call(path, body=None):
        calls.append((path, body))
        if path == "/models/refresh":
            return {"type": "result", "generation": body["generation"], "models": []}
        return {"models": [{"providerId": "openai", "id": "model"}]}

    sidecar = SimpleNamespace(call=call, url="https://pi.invalid", _secret="synthetic")
    runtime = PiRuntime(sidecar, store, None)
    app.state.ai_service = SimpleNamespace(runtime=runtime)
    app.state.services = SimpleNamespace(metadata=SimpleNamespace(ai_credentials=store))
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id="alice", authentication_source="local_prototype")
    login = store.begin_login("bob", "openai", "openai")
    assert store.save("bob", "openai", "openai", {"type": "api_key", "key": "bob-old"}, login["generation"])
    with TestClient(app) as client:
        assert client.post(PERSONAL_KEY, json={"apiKey": "alice-old"}).json() == {"saved": True}
        yield client, store, runtime, calls


@pytest.mark.parametrize("status,code", [(409, "ai_credential_changed"), (503, "metadata_storage_unavailable")])
def test_failed_key_replacement_preserves_connected_generation(personal_key, monkeypatch, status, code):
    client, store, _, calls = personal_key
    before = store.get("alice", "openai")
    observed = []

    def reject(*args, **kwargs):
        observed.append(store.get("alice", "openai"))
        if status == 503:
            raise MetadataStorageUnavailableError("synthetic outage")
        return False

    monkeypatch.setattr(store, "save", reject)
    response = client.post(PERSONAL_KEY, json={"apiKey": "replacement"})
    assert response.status_code == status and response.json()["error"]["code"] == code
    assert "replacement" not in response.text and "alice-old" not in response.text
    assert observed == [before] and store.get("alice", "openai") == before
    assert calls == []


@pytest.mark.parametrize("disconnect", [False, True])
def test_replacement_loses_to_later_save_or_disconnect(personal_key, monkeypatch, disconnect):
    client, store, _, calls = personal_key
    save = store.save
    generation = store.get("alice", "openai")["generation"]

    def race(*args, **kwargs):
        monkeypatch.setattr(store, "save", save)
        if disconnect:
            assert client.delete(PERSONAL_KEY).json() == {"deleted": True}
        else:
            assert client.post(PERSONAL_KEY, json={"apiKey": "winner"}).json() == {"saved": True}
        return save(*args, **kwargs)

    monkeypatch.setattr(store, "save", race)
    response = client.post(PERSONAL_KEY, json={"apiKey": "loser"})
    assert response.status_code == 409
    current = store.get("alice", "openai")
    if disconnect:
        assert current is None
    else:
        assert current["credential"]["key"] == "winner"
    assert calls == [("/credentials/remove", {
        "owner": "alice", "credentialId": "openai", "generation": generation})]
    assert store.get("bob", "openai")["credential"]["key"] == "bob-old"


@pytest.mark.parametrize("fail_save", [False, True])
def test_delayed_first_save_cannot_change_the_winning_key_or_generation(personal_key, monkeypatch, fail_save):
    client, store, _, calls = personal_key
    client.app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id="new-owner", authentication_source="local_prototype")
    snapshot = store.begin_login
    save = store.save
    winner = None

    def first_snapshot(*args, **kwargs):
        nonlocal winner
        observed = snapshot(*args, **kwargs)
        monkeypatch.setattr(store, "begin_login", snapshot)
        assert not observed["connected"]
        assert client.post(PERSONAL_KEY, json={"apiKey": "winner"}).json() == {"saved": True}
        winner = store.get("new-owner", "openai")
        assert winner["generation"] == observed["generation"] + 1
        if fail_save:
            monkeypatch.setattr(store, "save", lambda *args, **kwargs: False)
        return observed

    monkeypatch.setattr(store, "begin_login", first_snapshot)
    response = client.post(PERSONAL_KEY, json={"apiKey": "delayed"})
    assert winner is not None and store.get("new-owner", "openai") == winner
    assert response.status_code == 409 and calls == []
    assert save("new-owner", "openai", "openai", winner["credential"], winner["generation"])


@pytest.mark.parametrize("initially_connected", [False, True])
def test_delayed_status_preserves_newer_catalog_and_denial(personal_key, monkeypatch, initially_connected):
    client, store, runtime, _ = personal_key
    if not initially_connected:
        client.delete(PERSONAL_KEY)
    snapshot = store.list

    def delayed_list(owner):
        stale = snapshot(owner)
        monkeypatch.setattr(store, "list", snapshot)
        assert client.post(PERSONAL_KEY, json={"apiKey": "new-key"}).status_code == 200
        generation = store.get(owner, "openai")["generation"]
        assert runtime.status(owner, refresh=True)["healthy"]
        runtime._deny_model(owner, "openai", "model", generation)
        return stale

    monkeypatch.setattr(store, "list", delayed_list)
    stale = runtime.status("alice")
    assert stale["healthy"]
    old = next(provider for provider in stale["providers"] if provider["id"] == "openai")
    assert old["catalogCheckedAt"] is None and old["models"][0]["status"] == "active"
    with pytest.raises(PiError, match="not available"):
        runtime.require_available_model("alice", "openai", "model")
    current = store.get("alice", "openai")
    assert runtime._account_catalog("alice", "openai", current["generation"])["ids"] == frozenset()
    assert runtime._denied_models("alice", store.list("alice")) == {("openai", "model")}


def test_delayed_refresh_error_does_not_follow_a_replacement(personal_key, monkeypatch):
    client, store, runtime, _ = personal_key
    refresh = runtime._refresh_account_catalog

    def delayed_refresh(owner, stale):
        assert client.post(PERSONAL_KEY, json={"apiKey": "replacement"}).status_code == 200
        failed = refresh(owner, stale)
        assert failed["error"]
        current = refresh(owner, store.list(owner)[0])
        assert current["error"] is None
        return failed

    monkeypatch.setattr(runtime, "_refresh_account_catalog", delayed_refresh)
    status = runtime.status("alice", refresh=True)
    provider = next(item for item in status["providers"] if item["id"] == "openai")
    assert provider["authenticated"] and provider["catalogCheckedAt"]
    assert provider["catalogError"] is None and status["message"] is None


def test_delayed_disconnect_targets_only_the_revoked_generation(personal_key, monkeypatch):
    client, store, runtime, calls = personal_key
    revoked = store.get("alice", "openai")["generation"]
    delete = store.delete

    def reconnect_after_delete(owner, credential_id):
        result = delete(owner, credential_id)
        assert client.post(PERSONAL_KEY, json={"apiKey": "new-key"}).status_code == 200
        generation = store.get(owner, credential_id)["generation"]
        assert runtime.status(owner, refresh=True)["healthy"]
        runtime._deny_model(owner, "openai", "model", generation)
        return result

    monkeypatch.setattr(store, "delete", reconnect_after_delete)
    assert client.delete(PERSONAL_KEY).json() == {"deleted": True}
    current = store.get("alice", "openai")
    assert current["credential"]["key"] == "new-key"
    assert runtime._account_catalog("alice", "openai", current["generation"])["ids"] == frozenset()
    assert runtime._denied_models("alice", store.list("alice")) == {("openai", "model")}
    assert calls[-1] == ("/credentials/remove", {
        "owner": "alice", "credentialId": "openai", "generation": revoked})


def test_replacement_stops_stalled_inference_and_allows_a_new_turn(personal_key, monkeypatch):
    client, store, runtime, _ = personal_key
    old = store.get("alice", "openai")
    entered, cancelled = Event(), Event()
    call = runtime.client.call

    def cancel_stalled(path, body=None):
        if path == "/credentials/remove" and body == {
            "owner": "alice", "credentialId": "openai", "generation": old["generation"],
        }:
            cancelled.set()
        return call(path, body)

    def opener(request, timeout):
        body = json.loads(request.data)
        if body["generation"] == old["generation"]:
            entered.set()
            assert cancelled.wait(5)
            return io.BytesIO(b'{"type":"error","code":"cancelled"}')
        assert body["credential"]["key"] == "replacement"
        return io.BytesIO(b'{"type":"result","text":"new"}')

    runtime.client.call = cancel_stalled
    runtime._open = opener
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(runtime.run, "alice", "old", "openai", "model", "system", "question", [])
        try:
            assert entered.wait(5)
            with monkeypatch.context() as patch:
                patch.setattr(store, "save", lambda *args, **kwargs: False)
                assert client.post(PERSONAL_KEY, json={"apiKey": "rejected"}).status_code == 409
            assert not cancelled.is_set() and not running.done()
            assert client.post(PERSONAL_KEY, json={"apiKey": "replacement"}).json() == {"saved": True}
            assert cancelled.is_set()
            with pytest.raises(PiError) as caught:
                running.result(timeout=5)
            assert caught.value.code == "credentials_changed" and caught.value.status == 409
            assert runtime.run("alice", "new", "openai", "model", "system", "question", []).text == "new"
        finally:
            cancelled.set()


@pytest.mark.parametrize("operation", ["refresh", "turn"])
def test_replacement_before_dispatch_never_sends_the_revoked_key(personal_key, monkeypatch, operation):
    client, store, runtime, calls = personal_key
    get = store.get

    def replace():
        assert client.post(PERSONAL_KEY, json={"apiKey": "replacement"}).status_code == 200
        return True

    if operation == "refresh":
        def delayed_get(owner, credential_id):
            record = get(owner, credential_id)
            monkeypatch.setattr(store, "get", get)
            replace()
            return record

        monkeypatch.setattr(store, "get", delayed_get)
        status = runtime.status("alice", refresh=True)
        assert all(path != "/models/refresh" for path, _ in calls)
        assert status["healthy"] and status["message"] is None
    else:
        runtime._open = lambda *args, **kwargs: pytest.fail("dispatched a revoked credential")
        with pytest.raises(PiError) as caught:
            runtime.run("alice", "old", "openai", "model", "system", "question", [], is_authorized=replace)
        assert caught.value.code == "credentials_changed"
    assert get("alice", "openai")["credential"]["key"] == "replacement"
    assert not runtime._identities


def test_replacement_fences_a_late_completion_even_when_cancellation_fails(personal_key):
    client, store, runtime, calls = personal_key
    before = store.get("alice", "openai")
    call = runtime.client.call

    def offline_during_removal(path, body=None):
        result = call(path, body)
        if path == "/credentials/remove":
            raise OSError("synthetic outage")
        return result

    def opener(request, timeout):
        body = json.loads(request.data)
        assert body["credential"] == before["credential"]
        assert client.post(PERSONAL_KEY, json={"apiKey": "replacement"}).json() == {"saved": True}
        return io.BytesIO(json.dumps({"type": "result", "text": "late", "generation": body["generation"],
                                      "credential": body["credential"]}).encode())

    runtime.client.call = offline_during_removal
    runtime._open = opener
    with pytest.raises(PiError) as caught:
        runtime.run("alice", "old", "openai", "model", "system", "question", [])
    assert caught.value.code == "credentials_changed"
    saved = store.get("alice", "openai")
    assert saved["generation"] > before["generation"] and saved["credential"]["key"] == "replacement"
    assert [body for path, body in calls if path == "/credentials/remove"] == [
        {"owner": "alice", "credentialId": "openai", "generation": before["generation"]}]
    assert not runtime._identities


def test_replacement_renews_only_the_owner_and_invalidates_old_model_availability(personal_key, monkeypatch):
    client, store, runtime, _ = personal_key
    now = store._clock()
    monkeypatch.setattr(store, "_clock", lambda: now)
    now += timedelta(days=29)
    old = store.get("alice", "openai")
    runtime._deny_model("alice", "openai", "model", old["generation"])
    status = runtime.status("alice", refresh=True)
    assert not next(provider for provider in status["providers"] if provider["id"] == "openai")["available"]
    assert runtime._account_catalogs
    assert client.post(PERSONAL_KEY, json={"apiKey": "replacement"}).json() == {"saved": True}
    now += timedelta(days=1)
    assert store.get("bob", "openai") is None
    runtime.require_available_model("alice", "openai", "model")
    assert not runtime._account_catalogs and not runtime._model_denials
    now += timedelta(days=29)
    assert store.get("alice", "openai") is None


def test_post_save_cleanup_cannot_cancel_new_turn_or_clear_new_generation(personal_key, monkeypatch):
    client, store, runtime, calls = personal_key
    committed, resume = Event(), Event()
    save = store.save

    def pause_after_save(*args, **kwargs):
        saved = save(*args, **kwargs)
        committed.set()
        assert resume.wait(5)
        return saved

    monkeypatch.setattr(store, "save", pause_after_save)
    with ThreadPoolExecutor(max_workers=1) as pool:
        saving = pool.submit(client.post, PERSONAL_KEY, json={"apiKey": "replacement"})
        try:
            assert committed.wait(5)
            current = store.get("alice", "openai")
            assert current["credential"]["key"] == "replacement"
            assert store.get("bob", "openai")["credential"]["key"] == "bob-old"

            def opener(request, timeout):
                body = json.loads(request.data)
                assert body["credential"] == current["credential"]
                runtime._deny_model("alice", "openai", "other", body["generation"])
                resume.set()
                assert saving.result(timeout=5).json() == {"saved": True}
                return io.BytesIO(b'{"type":"result","text":"new"}')

            runtime._open = opener
            reply = runtime.run("alice", "new", "openai", "model", "system", "question", [])
        finally:
            resume.set()
    assert reply.text == "new" and not runtime._identities
    assert ("openai", "other") in runtime._denied_models("alice", store.list("alice"))
    assert calls == [("/models", None), ("/credentials/remove", {
        "owner": "alice", "credentialId": "openai", "generation": current["generation"] - 1})]


@pytest.mark.parametrize("enabled", [False, True])
def test_explicit_personal_disconnect_fences_writes_without_a_second_delete(personal_key, enabled):
    client, store, _, calls = personal_key
    if not enabled:
        client.app.state.ai_service.runtime = None
    before = store.get("alice", "openai")
    assert client.delete(PERSONAL_KEY).json() == {"deleted": True}
    assert store.get("alice", "openai") is None
    assert not store.save("alice", "openai", "openai", before["credential"], before["generation"])
    assert store.get("bob", "openai")["credential"]["key"] == "bob-old"
    removal = {"owner": "alice", "credentialId": "openai", "generation": before["generation"]}
    assert calls == ([("/credentials/remove", removal)] if enabled else [])
    assert store.begin_login("alice", "openai", "openai")["generation"] == before["generation"] + 2


def test_zen_key_is_admin_managed_and_never_returned_to_client():
    app = FastAPI()
    app.include_router(router)
    app.include_router(admin_router)
    install_api_error_handlers(app)
    store = MemoryInstanceAiProviderStore()
    app.state.auth = Auth()
    app.state.services = SimpleNamespace(
        metadata=SimpleNamespace(ai_instance_providers=store),
        connections=_connections(app.state.auth))
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id="admin", authentication_source="local_prototype")
    client = TestClient(app)

    assert client.post("/api/v1/ai/credentials/opencode", json={"apiKey": "secret-zen-key"}).status_code == 422
    response = client.put("/api/v1/admin/ai/zen/credential", json={"apiKey": "secret-zen-key"})
    assert response.status_code == 200 and response.json()["connected"] is True
    assert "secret-zen-key" not in response.text
    grant = {"userId": "alice", "product": "schemii", "connectionOwnerId": None, "connectionId": None}
    assert client.put("/api/v1/admin/ai/zen/grants", json=grant).status_code == 200
    listing = client.get("/api/v1/admin/ai/zen")
    assert listing.status_code == 200
    assert listing.json()["grants"] == [grant]
    assert "secret-zen-key" not in listing.text
    assert store.resolve("alice", "schemii")["credential"] == "secret-zen-key"

    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id="alice", authentication_source="local_prototype")
    assert client.get("/api/v1/admin/ai/zen").status_code == 403
    assert client.put("/api/v1/admin/ai/zen/credential", json={"apiKey": "replacement"}).status_code == 403
    assert client.delete("/api/v1/admin/ai/zen/credential").status_code == 403
    assert store.resolve("alice", "schemii")["credential"] == "secret-zen-key"

    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id="admin", authentication_source="local_prototype")
    assert client.request("DELETE", "/api/v1/admin/ai/zen/grants", json=grant).json() == {"deleted": True}
    assert store.resolve("alice", "schemii") is None
    assert client.delete("/api/v1/admin/ai/zen/credential").json()["connected"] is False


def test_provider_status_passes_server_resolved_product_scope():
    app = FastAPI()
    app.include_router(router)
    install_api_error_handlers(app)
    calls = []
    def runtime_status(owner, *, refresh=False, zen_scope=None):
        calls.append((owner, refresh, zen_scope()))
        return {"enabled": True, "healthy": True, "providers": []}
    app.state.ai_service = SimpleNamespace(runtime=SimpleNamespace(status=runtime_status))
    app.state.schemoo_ai = SimpleNamespace(
        _zen_scope=lambda owner, resource, request: ("schemoo", owner, "pg_" + "a" * 32))
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id="alice", authentication_source="local_prototype")
    client = TestClient(app)
    response = client.get("/api/v1/ai/status?product=schemoo&resourceId=model_123&refresh=true")
    assert response.status_code == 200
    assert calls == [("alice", True, ("schemoo", "alice", "pg_" + "a" * 32))]
    assert client.get("/api/v1/ai/status?product=schemoo").status_code == 422


def test_shared_codex_admin_controls_connection_model_reasoning_and_exact_grant():
    app = FastAPI()
    app.include_router(shared_codex_router)
    install_api_error_handlers(app)
    credentials = MemoryAiCredentialStore()
    credentials.begin_login("admin", "codex-prototype", "openai-codex")
    credentials.save("admin", "codex-prototype", "openai-codex",
                     {"type": "oauth", "refresh": "private-refresh-token"}, 1)
    instance = MemoryInstanceAiProviderStore()
    app.state.auth = Auth()
    app.state.services = SimpleNamespace(
        metadata=SimpleNamespace(ai_instance_providers=instance, ai_credentials=credentials),
        connections=_connections(app.state.auth))
    app.state.ai_service = SimpleNamespace(runtime=SimpleNamespace(
        _supported_models=lambda: [{"providerId": "openai-codex", "id": "gpt-6-luna",
                                    "name": "GPT-6 Luna", "reasoningLevels": ["default", "high"]}],
        instance_codex_catalog=lambda: {"verifiedModels": [{"id": "gpt-6-luna",
            "reasoningLevels": ["default", "high"]}], "catalogCheckedAt": None},
        test_instance_codex=lambda: {"connected": True, "checkedAt": "now", "models": [
            {"providerId": "openai-codex", "id": "gpt-6-luna"}]}))
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id="admin", authentication_source="local_prototype")
    client = TestClient(app)
    assert client.get("/api/v1/admin/ai/shared-codex").json()["sourceConnected"] is True
    connected = client.put("/api/v1/admin/ai/shared-codex/credential")
    assert connected.status_code == 200 and connected.json()["connected"] is True
    grant = {"userId": "alice", "product": "schemii", "connectionOwnerId": None,
             "connectionId": None, "modelId": "gpt-6-luna", "reasoningEffort": "high"}
    assert client.put("/api/v1/admin/ai/shared-codex/grants", json=grant).status_code == 200
    listing = client.get("/api/v1/admin/ai/shared-codex")
    assert listing.status_code == 200
    assert listing.json()["grants"][0].items() >= grant.items()
    appended = {**grant, "reasoningEffort": "default"}
    assert client.post("/api/v1/admin/ai/shared-codex/grants", json=appended).status_code == 200
    assert len(client.get("/api/v1/admin/ai/shared-codex").json()["grants"]) == 2
    assert client.request("DELETE", "/api/v1/admin/ai/shared-codex/model-grants",
                          json=appended).json() == {"deleted": True}
    assert client.get("/api/v1/admin/ai/shared-codex").json()["grants"][0]["reasoningEffort"] == "high"
    assert "private-refresh-token" not in listing.text + connected.text
    assert client.post("/api/v1/admin/ai/shared-codex/test").json()["models"][0]["id"] == "gpt-6-luna"
    credentials.delete("admin", "codex-prototype")
    detached_source = client.get("/api/v1/admin/ai/shared-codex").json()
    assert detached_source["sourceConnected"] is False and detached_source["connected"] is True
    invalid = client.put("/api/v1/admin/ai/shared-codex/grants",
                         json={**grant, "reasoningEffort": "max"})
    assert invalid.status_code == 422 and instance.get_grant("alice", "schemii", provider_id="openai-codex")["reasoningEffort"] == "high"
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id="alice", authentication_source="local_prototype")
    assert client.get("/api/v1/admin/ai/shared-codex").status_code == 403
    assert client.put("/api/v1/admin/ai/shared-codex/credential").status_code == 403
    assert client.post("/api/v1/admin/ai/shared-codex/test").status_code == 403


def test_role_ai_grants_require_same_role_scope_and_verified_model():
    app = FastAPI()
    app.include_router(shared_codex_router)
    app.include_router(admin_router)
    install_api_error_handlers(app)
    instance = MemoryInstanceAiProviderStore()
    auth = Auth()
    source = "pg_" + "a" * 32
    role = {"id": "role_reports", "user_ids": ["alice"],
            "capabilities": ["schemii:access"],
            "connections": [{"owner_id": SCHEMII_CONNECTION_OWNER_ID,
                             "connection_id": source, "allow_authoring": True}],
            "dashboards": []}
    auth.roles["role_reports"] = role
    app.state.auth = auth
    app.state.services = SimpleNamespace(
        metadata=SimpleNamespace(ai_instance_providers=instance),
        connections=_connections(auth))
    profile = app.state.services.connections.create_schemii_owned(PostgresConnectionCreate(
        name="Reports", host="localhost", database="reports", username="reader", password="unused"))
    role["connections"][0]["connection_id"] = profile.id
    source = profile.id
    verified = [{"id": "gpt-6-luna", "reasoningLevels": ["default", "high"]}]
    app.state.ai_service = SimpleNamespace(runtime=SimpleNamespace(
        instance_codex_catalog=lambda: {"verifiedModels": verified},
        _supported_models=lambda: [{"providerId": "openai-codex", **verified[0]}]))
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id="admin", authentication_source="local_prototype")
    client = TestClient(app)
    body = {"roleId": "role_reports", "product": "schemii",
            "connectionOwnerId": SCHEMII_CONNECTION_OWNER_ID,
            "connectionId": source, "modelId": "gpt-6-luna", "reasoningEffort": "high"}
    response = client.put("/api/v1/admin/ai/shared-codex/role-grants", json=body)
    assert response.status_code == 200
    assert client.get("/api/v1/admin/ai/shared-codex/role-grants").json()["grants"] == [
        {**response.json(), "active": True}]
    assert client.put("/api/v1/admin/ai/shared-codex/role-grants",
                      json={**body, "reasoningEffort": "max"}).status_code == 422
    assert client.put("/api/v1/admin/ai/shared-codex/role-grants",
                      json={**body, "roleId": "role_personal_alice"}).status_code == 422
    role["connections"].clear()
    stale = client.get("/api/v1/admin/ai/shared-codex/role-grants").json()["grants"][0]
    assert stale["active"] is False and stale["issue"]
    assert client.put("/api/v1/admin/ai/shared-codex/role-grants", json=body).status_code == 422
    assert client.request("DELETE", "/api/v1/admin/ai/shared-codex/role-grants",
                          json=body).json() == {"deleted": True}
