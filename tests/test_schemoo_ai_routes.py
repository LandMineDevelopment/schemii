"""HTTP integration with real product services and a deterministic provider."""
from dataclasses import replace, asdict
import json
from types import SimpleNamespace

import pytest
from schemii.common.ai.pi import PiReply
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.postgres.models import PostgresNamespace
from schemii.schemoo.catalog import ModelCatalogs
from test_schemoo_routes import setup
from test_schemoo_ai_conversations import FakeRuntime, call


def create(api, model):
    response=api.post("/api/v1/schemoo/ai/chats",json={"modelId":model["id"],"providerId":"openai","aiModelId":"fixture","modes":{}})
    assert response.status_code == 201,response.text
    return response.json()


def test_chat_http_tools_context_and_owner_boundary(setup):
    api,model,_,_=setup
    api.app.state.schemoo_ai.runtime=FakeRuntime([call({"operation":"get_model","args":{}}),PiReply("Model has one source.",())])
    chat=create(api,model)
    url=f"/api/v1/schemoo/ai/chats/{chat['id']}"
    sent=api.post(url+"/messages",json={"text":"Inspect my model","expectedRevision":chat["revision"]})
    assert sent.status_code == 202,sent.text
    snapshot=api.get(url).json()
    assert snapshot["status"] == "idle"
    assert snapshot["messages"][-1]["text"] == "Model has one source."
    assert snapshot["activity"][0]["operation"] == "get_model"
    assert api.get("/api/v1/schemoo/ai/chats").json()["chats"][0]["id"] == chat["id"]
    api.app.dependency_overrides[get_current_principal]=lambda:Principal(user_id="other",authentication_source="local_prototype")
    assert api.get(url).status_code == 404
    assert api.post("/api/v1/schemoo/ai/chats",json={"modelId":model["id"],"providerId":"openai","aiModelId":"fixture"}).status_code == 404


def test_reviewed_model_change_uses_real_revision_and_completes_followup(setup):
    api,model,_,calls=setup
    calls.clear()
    definition = {**model["definition"], "sourceContract": {},
                  "nodes": [*model["definition"]["nodes"], {"id": "manager", "table": "people", "label": "Manager"}],
                  "edges": [{"id": "link", "kind": "logical", "source": "people", "target": "manager",
                             "sourceColumn": "id", "targetColumn": "id"}]}
    action={"operation":"update_model","args":{"expectedRevision":1,"name":"Reviewed model",
                                               "definition":definition,"catalogFingerprint":"untrusted"}}
    api.app.state.schemoo_ai.runtime=FakeRuntime([call(action),PiReply("Renamed the model.",())])
    chat=create(api,model); url=f"/api/v1/schemoo/ai/chats/{chat['id']}"
    api.post(url+"/messages",json={"text":"Rename it","expectedRevision":chat["revision"]})
    pending=api.get(url).json()
    assert pending["status"] == "waiting_approval"
    assert api.get(f"/api/v1/schemoo/models/{model['id']}").json()["revision"] == 1
    assert calls == []
    body={"pendingId":pending["pending"]["id"],"expectedRevision":pending["revision"],"approved":True}
    assert api.post(url+"/approval",json=body).status_code == 202
    done=api.get(url).json()
    assert done["status"] == "idle",done
    assert done["messages"][-1]["text"] == "Renamed the model."
    saved = api.get(f"/api/v1/schemoo/models/{model['id']}").json()
    assert saved["name"] == "Reviewed model" and saved["revision"] == 2
    assert saved["definition"]["sourceContract"] == model["definition"]["sourceContract"]
    assert saved["catalogFingerprint"] == model["catalogFingerprint"]
    assert api.post(url+"/approval",json=body).status_code == 409
    assert calls == [True]


def test_preference_change_invalidates_pending_authority(setup):
    api,model,_,_=setup
    api.app.state.schemoo_ai.runtime=FakeRuntime([call({"operation":"delete_model","args":{"expectedRevision":1}})])
    chat=create(api,model); url=f"/api/v1/schemoo/ai/chats/{chat['id']}"
    api.post(url+"/messages",json={"text":"Delete","expectedRevision":chat["revision"]})
    pending=api.get(url).json()
    update=api.put(url+"/preferences",json={"expectedRevision":pending["revision"],"providerId":"openai","aiModelId":"fixture","modes":{"delete_model":"disabled"}})
    assert update.status_code == 200,update.text
    assert update.json()["status"] == "idle"
    assert update.json()["pending"] is None
    assert api.get(f"/api/v1/schemoo/models/{model['id']}").status_code == 200


def test_chat_capacity_and_prompt_rejections_reach_metadata_handler(setup):
    api, model, _, _ = setup
    service = api.app.state.schemoo_ai
    service.runtime = FakeRuntime([])
    service.policy = replace(service.policy, maximum_chats_per_workspace=1)
    service.store.policy = service.policy
    chat = create(api, model)
    rejected = api.post("/api/v1/schemoo/ai/chats", json={"modelId": model["id"],
        "providerId": "openai", "aiModelId": "fixture"})
    assert rejected.status_code == 409
    assert "Delete an old chat" in rejected.json()["error"]["message"]
    prompt = "private-query-value" + "x" * service.policy.prompt_bytes
    rejected = api.post(f"/api/v1/schemoo/ai/chats/{chat['id']}/messages", json={
        "text": prompt, "expectedRevision": chat["revision"]})
    assert rejected.status_code == 413
    events = api.app.state.services.metadata.limit_events.events()
    assert [event.notice.limit_name for event in events] == [
        "ai.maximum_chats_per_workspace", "ai.prompt_bytes"]
    assert "private-query-value" not in repr([asdict(event) for event in events])


def test_turn_capacity_rejection_identifies_owner_limit_in_metadata(setup):
    api, model, _, _ = setup
    service = api.app.state.schemoo_ai
    service.runtime = FakeRuntime([])
    chat = create(api, model)
    owner = model["ownerId"]
    for index in range(service.policy.maximum_concurrent_turns_per_user):
        service.active[owner, "occupied-" + str(index)] = {"turnId": "pending"}
    response = api.post(f"/api/v1/schemoo/ai/chats/{chat['id']}/messages", json={
        "text": "hello", "expectedRevision": chat["revision"]})
    assert response.status_code == 429
    event = api.app.state.services.metadata.limit_events.events()[-1]
    assert event.notice.limit_name == "ai.maximum_concurrent_turns_per_user"
    assert event.notice.observed_value == service.policy.maximum_concurrent_turns_per_user
    assert not service.runtime.requests


def test_first_model_chat_adopts_created_model_and_keeps_history(setup):
    api, existing, _, _ = setup
    source = existing["connectionId"]
    assert api.delete(f"/api/v1/schemoo/models/{existing['id']}",
        params={"expected_revision": existing["revision"]}).status_code == 204
    assert api.get("/api/v1/schemoo/models").json()["models"] == []

    create_action = {"operation": "create_model", "args": {"name": "From chat",
        "connectionId": source, "database": "warehouse", "namespace": "public"}}
    runtime = FakeRuntime([call(create_action), PiReply("Created the model.", ()),
        call({"operation": "get_model", "args": {}}), PiReply("The model is open.", ())])
    api.app.state.schemoo_ai.runtime = runtime
    response = api.post("/api/v1/schemoo/ai/chats", json={"modelId": "",
        "sourceConnectionId": source, "providerId": "openai", "aiModelId": "fixture"})
    assert response.status_code == 201, response.text
    chat = response.json()
    url = f"/api/v1/schemoo/ai/chats/{chat['id']}"
    assert chat["modelId"] == "" and chat["sourceConnectionId"] == source

    queued = api.post(url + "/messages", json={"text": "Create my first model",
        "expectedRevision": chat["revision"]})
    assert queued.status_code == 202, queued.text
    pending = api.get(url).json()
    assert pending["status"] == "waiting_approval"
    assert api.get("/api/v1/schemoo/models").json()["models"] == []
    approved = api.post(url + "/approval", json={"pendingId": pending["pending"]["id"],
        "expectedRevision": pending["revision"], "approved": True})
    assert approved.status_code == 202, approved.text
    adopted = api.get(url).json()
    assert adopted["status"] == "idle" and adopted["modelId"].startswith("model_")
    assert adopted["activity"][0]["operation"] == "create_model"
    assert api.get(f"/api/v1/schemoo/ai/chats?model_id={adopted['modelId']}").json()["chats"][0]["id"] == chat["id"]
    followup = api.post(url + "/messages", json={"text": "Inspect it",
        "expectedRevision": adopted["revision"]})
    assert followup.status_code == 202, followup.text
    latest = api.get(url).json()
    assert latest["status"] == "idle" and latest["modelId"] == adopted["modelId"]
    assert latest["activity"][-1]["operation"] == "get_model"
    assert latest["messages"][-1]["text"] == "The model is open."


def test_schema_discovery_after_empty_public_in_reopened_source_chat(setup, monkeypatch):
    api, model, _, _ = setup
    service = api.app.state.schemoo_ai
    source = model["connectionId"]
    reads = []

    def inspect(connection, namespace):
        reads.append((connection.id, namespace))
        table = SimpleNamespace(name="invoices", columns=[])
        return SimpleNamespace(tables=[table] if namespace == "Sales EU" else [], relationships=[], fingerprint="one")

    def discover(connection):
        reads.append((connection.id, "list"))
        return [PostgresNamespace(name=name, system=False) for name in ("public", "Archives", "Sales EU")]

    monkeypatch.setattr(service.services.model_catalogs, "get", ModelCatalogs().get)
    monkeypatch.setattr(service.services.postgres, "introspect", inspect)
    monkeypatch.setattr(service.services.postgres, "list_namespaces", discover)
    listing = {"operation": "list_namespaces", "args": {"connectionId": source}}

    def catalog(namespace):
        return call({"operation": "catalog", "args": {"connectionId": source, "namespace": namespace}})

    def pick_sales(*args, messages, **kwargs):
        receipt = json.loads(messages[-1]["content"][0]["text"])["results"][0]["result"]
        return catalog(next(name for name in receipt["namespaces"] if "Sales" in name))

    def request_schemas(owner, turn, provider, ai_model, system, prompt, tools, **kwargs):
        schema = tools[0]["parameters"]
        assert tools[0]["name"] == "schemoo_actions"
        assert {"$ref": "#/$defs/SchemooListNamespaces"} in schema["properties"]["actions"]["items"]["anyOf"]
        assert schema["$defs"]["ConnectionArguments"]["required"] == ["connectionId"]
        return call(listing)

    runtime = FakeRuntime([catalog("public"), request_schemas, pick_sales, PiReply("Found invoices.", ())])
    service.runtime = runtime
    chat = api.post("/api/v1/schemoo/ai/chats", json={"sourceConnectionId": source,
        "providerId": "openai", "aiModelId": "fixture"}).json()
    assert chat["modes"]["list_namespaces"] == "ask"
    # Reopen a chat saved before schema discovery existed.
    service.store.update(model["ownerId"], chat["id"], lambda value: value["modes"].pop("list_namespaces"))
    url = f"/api/v1/schemoo/ai/chats/{chat['id']}"
    reopened = api.get(url).json()
    assert reopened["modes"]["list_namespaces"] == "ask"
    assert api.post(url + "/messages", json={"text": "Check public, then find sales invoices.",
        "expectedRevision": reopened["revision"]}).status_code == 202
    pending = api.get(url).json()
    assert pending["pending"]["actions"] == [listing]
    assert reads == [(source, "public")] and "Sales EU" not in str(runtime.requests)
    assert json.loads(runtime.requests[1][-1]["content"][0]["text"])[0]["result"]["tables"] == []
    assert api.post(url + "/approval", json={"approved": True, "pendingId": pending["pending"]["id"],
        "expectedRevision": pending["revision"]}).status_code == 202
    assert reads == [(source, "public"), (source, "list"), (source, "Sales EU")]
    assert "invoices" in runtime.requests[-1][-1]["content"][0]["text"]
    saved = api.get(url).json()
    assert saved["status"] == "idle" and saved["sourceConnectionId"] == source
    assert "Sales EU" not in str(saved)
    assert [item["status"] for item in saved["activity"]] == ["succeeded"] * 3
    assert all(not {"result", "action", "page", "executionId"} & item.keys() for item in saved["activity"])


def test_approval_after_restart_keeps_only_fresh_schema_names_in_provider_context(setup, monkeypatch):
    api, model, catalog, _ = setup
    service = api.app.state.schemoo_ai
    args = {"connectionId": model["connectionId"]}
    catalog["tables"][0]["name"] = "unrelated_table_snapshot"
    monkeypatch.setattr(service.services.postgres, "list_namespaces",
        lambda connection: [PostgresNamespace(name="Sales EU", system=False)])
    batch = call({"operation": "catalog", "args": {**args, "namespace": "public"}},
                 {"operation": "list_namespaces", "args": args})
    service.runtime = FakeRuntime([batch, PiReply("Found one schema.", ())])
    chat = create(api, model)
    url = f"/api/v1/schemoo/ai/chats/{chat['id']}"
    api.post(url + "/messages", json={"text": "Inspect public and list schemas.", "expectedRevision": chat["revision"]})
    pending = api.get(url).json()
    service.continuations.clear()  # Pending approval survives a restart, native tool history does not.
    assert api.post(url + "/approval", json={"approved": True, "pendingId": pending["pending"]["id"],
        "expectedRevision": pending["revision"]}).status_code == 202
    resumed = service.runtime.requests[-1][-1]["content"]
    assert "Sales EU" in resumed and "unrelated_table_snapshot" not in resumed
    saved = api.get(url).json()
    assert saved["status"] == "idle" and "Sales EU" not in str(saved)


@pytest.mark.parametrize("bound,operation,mode", [
    (False, "list_namespaces", "ask"), (False, "catalog", "automatic"),
    (True, "list_namespaces", "automatic"), (True, "catalog", "ask"),
    (False, "list_namespaces", "disabled"),
])
def test_source_reads_cannot_switch_connections_or_bypass_disabled(setup, monkeypatch, bound, operation, mode):
    api, model, _, calls = setup
    calls.clear()
    service = api.app.state.schemoo_ai
    source = model["connectionId"]
    other = api.post("/api/v1/connections", json={"name": "Other", "host": "localhost",
        "database": "warehouse", "username": "reader"}).json()["id"]
    args = {"connectionId": source if mode == "disabled" else other}
    if operation == "catalog":
        args["namespace"] = "public"
    monkeypatch.setattr(service.services.postgres, "list_namespaces", lambda connection: pytest.fail("unexpected read"))
    runtime = FakeRuntime([call({"operation": operation, "args": args}), PiReply("No access.", ())])
    scopes = []
    runtime.require_instance_policy = lambda owner, provider, ai_model, effort, scope: scopes.append(scope())
    service.runtime = runtime
    selection = {"modelId": model["id"]} if bound else {"sourceConnectionId": source}
    chat = api.post("/api/v1/schemoo/ai/chats", json={**selection, "providerId": "instance-codex",
        "aiModelId": "fixture", "modes": {operation: mode}}).json()
    url = f"/api/v1/schemoo/ai/chats/{chat['id']}"
    assert api.post(url + "/messages", json={"text": "Inspect schemas", "expectedRevision": chat["revision"]}).status_code == 202
    if mode == "ask":
        pending = api.get(url).json()
        assert api.post(url + "/approval", json={"approved": True, "pendingId": pending["pending"]["id"],
            "expectedRevision": pending["revision"]}).status_code == 202
    expected = "permission_denied" if mode == "disabled" else "ai_source_mismatch"
    assert expected in runtime.requests[-1][-1]["content"][0]["text"]
    assert set(scopes) == {("schemoo", model["ownerId"], source)}
    assert not calls


def test_bootstrap_preferences_recheck_selected_source_for_shared_codex(setup):
    api, model, _, _ = setup
    source = model["connectionId"]
    runtime = FakeRuntime([])
    scopes = []
    runtime.require_instance_policy = lambda owner, provider, ai_model, effort, scope: scopes.append(scope())
    api.app.state.schemoo_ai.runtime = runtime
    response = api.post("/api/v1/schemoo/ai/chats", json={"modelId": "",
        "sourceConnectionId": source, "providerId": "instance-codex", "aiModelId": "fixture"})
    assert response.status_code == 201, response.text
    chat = response.json()
    update = api.put(f"/api/v1/schemoo/ai/chats/{chat['id']}/preferences", json={
        "expectedRevision": chat["revision"], "providerId": "instance-codex",
        "aiModelId": "fixture", "modes": {"create_model": "automatic"}})
    assert update.status_code == 200, update.text
    assert update.json()["sourceConnectionId"] == source
    assert update.json()["modes"]["create_model"] == "automatic"
    assert scopes == [("schemoo", model["ownerId"], source)] * 2


def test_bootstrap_chat_rejects_other_source_and_missing_source_for_shared_codex(setup):
    api, model, _, _ = setup
    source = model["connectionId"]
    other = api.post("/api/v1/connections", json={"name": "Other", "host": "localhost",
        "database": "warehouse", "username": "reader"}).json()["id"]
    runtime = FakeRuntime([call({"operation": "create_model", "args": {
        "name": "Wrong source", "connectionId": other, "database": "warehouse",
        "namespace": "public"}}), PiReply("The selected source is required.", ())])
    api.app.state.schemoo_ai.runtime = runtime
    chat = api.post("/api/v1/schemoo/ai/chats", json={"modelId": "",
        "sourceConnectionId": source, "providerId": "openai", "aiModelId": "fixture",
        "modes": {"create_model": "automatic"}}).json()
    url = f"/api/v1/schemoo/ai/chats/{chat['id']}"
    sent = api.post(url + "/messages", json={"text": "Create on the other source",
        "expectedRevision": chat["revision"]})
    assert sent.status_code == 202, sent.text
    result = api.get(url).json()
    assert result["activity"][0]["status"] == "failed"
    assert len(api.get("/api/v1/schemoo/models").json()["models"]) == 1
    assert api.post("/api/v1/schemoo/ai/chats", json={"modelId": "",
        "providerId": "instance-codex", "aiModelId": "fixture"}).status_code == 422


def enable_current_account(api, owner):
    from schemii.common.auth.service import COOKIE, password_hash

    auth = api.app.state.auth
    with auth.store.transaction(write=True) as state:
        state["users"][owner] = dict(id=owner, username="owned-author", display_name="Owned author",
            is_admin=False, disabled=False, password_hash=password_hash("owned-password-only"))
        state["roles"]["owned-role"] = dict(id="owned-role", name="Owned role",
            capabilities=["schemoo:access"], user_ids=[owner], connections=[], dashboards=[])
    auth.enabled = True
    token, _ = auth.login("owned-author", "owned-password-only")
    api.cookies.set(COOKIE, token)
    api.headers["Origin"] = "https://localhost:8001"
    return auth


def revoke_current_account(auth, owner, revocation):
    with auth.store.transaction(write=True) as state:
        if revocation == "disable":
            state["users"][owner]["disabled"] = True
        else:
            state["roles"]["owned-role"]["capabilities"] = ["schemer:access"]


def test_assembled_report_chat_uses_its_own_product_and_preserves_resource_gate(setup):
    from schemii.common.api.errors import ApiProblem

    api, model, _, _ = setup
    auth = enable_current_account(api, model["ownerId"])
    service = api.app.state.schemer_ai
    # A Schemoo grant and provider/model selection cannot grant Schemer access.
    body = {"dashboardId": "dash_" + "a" * 32, "providerId": "openai", "aiModelId": "fixture"}
    with pytest.raises(ApiProblem) as denied:
        service.create(model["ownerId"], body)
    assert denied.value.code == "ai_access_revoked"
    with auth.store.transaction(write=True) as state:
        state["roles"]["owned-role"]["capabilities"] = ["schemer:access"]
    with pytest.raises(ApiProblem) as resource:
        service.create(model["ownerId"], body)
    assert resource.value.code == "report_access_required"
    assert service.store.list(model["ownerId"]) == []


@pytest.mark.parametrize("revocation", ["role_removal", "disable"])
def test_assembled_auth_rechecks_background_tools_after_http_admission(setup, revocation):
    api, model, _, _ = setup
    auth = enable_current_account(api, model["ownerId"])
    service = api.app.state.schemoo_ai
    assert service.auth is auth and api.app.state.schemer_ai.auth is auth
    action = {"operation": "update_explore", "args": {"expectedRevision": 1, "explore": {"limit": 23}}}

    def revoked_reply(*args, **kwargs):
        revoke_current_account(auth, model["ownerId"], revocation)
        return call(action)

    runtime = FakeRuntime([revoked_reply])
    service.runtime = runtime
    created = api.post("/api/v1/schemoo/ai/chats", json={"modelId": model["id"],
        "providerId": "openai", "aiModelId": "fixture", "modes": {"update_explore": "automatic"}})
    assert created.status_code == 201, created.text
    chat = created.json()
    response = api.post(f"/api/v1/schemoo/ai/chats/{chat['id']}/messages", json={
        "text": "Save the exploration", "expectedRevision": chat["revision"]})
    assert response.status_code == 202, response.text
    saved = service.store.get(model["ownerId"], chat["id"])
    assert saved["status"] == "failed" and saved["activity"] == [] and saved["pending"] is None
    assert not any(message["role"] == "assistant" for message in saved["messages"])
    assert api.app.state.services.models.get(model["ownerId"], model["id"]).explore_revision == 1
    assert len(runtime.requests) == 1 and not service.active
    assert api.get(f"/api/v1/schemoo/ai/chats/{chat['id']}").status_code == (
        401 if revocation == "disable" else 403)


@pytest.mark.parametrize("revocation", ["role_removal", "disable"])
@pytest.mark.parametrize("admission", ["message", "approval"])
def test_current_account_denial_preserves_unsent_message_or_pending_review(setup, revocation, admission):
    from copy import deepcopy
    from schemii.common.api.errors import ApiProblem

    api, model, _, _ = setup
    auth = enable_current_account(api, model["ownerId"])
    service = api.app.state.schemoo_ai
    runtime = FakeRuntime([call({"operation": "update_explore", "args": {
        "expectedRevision": 1, "explore": {"limit": 23}}})])
    service.runtime = runtime
    chat = create(api, model)
    if admission == "approval":
        response = api.post(f"/api/v1/schemoo/ai/chats/{chat['id']}/messages", json={
            "text": "Review this change", "expectedRevision": chat["revision"]})
        assert response.status_code == 202, response.text
    before = deepcopy(service.store.get(model["ownerId"], chat["id"]))
    if admission == "approval":
        assert before["status"] == "waiting_approval"
    requests = len(runtime.requests)
    revoke_current_account(auth, model["ownerId"], revocation)
    with pytest.raises(ApiProblem) as problem:
        if admission == "message":
            service.send(model["ownerId"], chat["id"], {
                "text": "Unsent change", "expectedRevision": before["revision"]})
        else:
            service.approval(model["ownerId"], chat["id"], {"pendingId": before["pending"]["id"],
                "expectedRevision": before["revision"], "approved": True})
    assert problem.value.status_code == 403 and problem.value.code == "ai_access_revoked"
    assert service.store.get(model["ownerId"], chat["id"]) == before
    assert len(runtime.requests) == requests and not service.active
    # Cleanup remains owner-bound even when a pending review has lost access.
    service.cancel(model["ownerId"], chat["id"])
    assert service.store.get(model["ownerId"], chat["id"])["status"] == "idle"
