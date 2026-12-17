"""Schemer chat authority follows the selected dashboard, including shared views."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from threading import RLock
from types import SimpleNamespace as NS

import pytest

from schemii.common.admin_config import AiPolicy
from schemii.common.ai.conversation_store import ConversationStore
from schemii.common.ai.conversations import Conversations
from schemii.common.api.errors import ApiProblem
from schemii.common.auth.middleware import permits_api
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID, PostgresConnectionProfile
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import InMemoryConnectionRepository
from schemii.common.postgres import PostgresColumn
from schemii.schemer import ai_tools
from schemii.schemer.dashboard_models import DashboardCreate
from schemii.schemer.dashboard_store import InMemoryDashboardRepository
from schemii.schemoo.catalog import ModelCatalogs
from schemii.schemoo.models import ModelCreate
from schemii.schemoo.store import InMemoryModelRepository


@pytest.fixture
def report():
    source_id, shared_id = "pg_" + "a" * 32, "pg_" + "b" * 32
    profiles = {
        source_id: NS(id=source_id, owner_id="author", host="postgres", port=5432,
                      database="sales", revision=1, ownership="user"),
        shared_id: NS(id=shared_id, owner_id=SCHEMII_CONNECTION_OWNER_ID, host="postgres", port=5432,
                      database="sales", revision=1, ownership="schemii"),
    }
    now = datetime.now(timezone.utc)
    profiles = {key: PostgresConnectionProfile(**vars(profile), name="Sales", username="reader",
        credential_stored=True, created_at=now, updated_at=now) for key, profile in profiles.items()}

    class Connections(ConnectionService):
        def __init__(self):
            super().__init__(InMemoryConnectionRepository(), ())
        def get(self, owner, key):
            assert owner == ("author" if key == source_id else SCHEMII_CONNECTION_OWNER_ID)
            return profiles[key]
        @contextmanager
        def use(self, owner, key):
            from schemii.common.connections.models import ResolvedPostgresConnection
            profile = self.get(owner, key)
            yield ResolvedPostgresConnection.model_validate(profile.model_dump(
                exclude={"created_at", "updated_at", "credential_stored"}))
    models = InMemoryModelRepository()
    dashboards = InMemoryDashboardRepository(models)
    model = models.create("author", ModelCreate(name="Sales", connection_id=source_id,
        database="sales", namespace="public", definition={"root":"sales", "nodes":[
            {"id":"sales", "table":"sales", "label":"Sales"}], "scopes":[
            {"id":"region", "label":"Region", "kind":"conditional", "requirement":"optional",
             "alternatives":[{"id":"region_one", "label":"One region",
                 "inputs":[{"id":"region_value", "label":"Choose region", "type":"text"}],
                 "conditions":[{"table":"sales", "column":"region", "operator":"eq",
                                "parameterId":"region_value"}]}]},
            {"id":"private", "label":"Private", "kind":"conditional", "requirement":"optional",
             "alternatives":[{"id":"private_one", "label":"Private option",
                 "inputs":[{"id":"secret_input", "label":"Secret", "type":"text"}],
                 "conditions":[{"table":"sales", "column":"secret", "operator":"eq",
                                "parameterId":"secret_input"}]}]}]}))
    dashboard = dashboards.create("author", DashboardCreate(name="Sales",model_id=model.id,
        model_revision=1, optional_filters=["region"]))
    grant = {"role_id":"east", "owner_id":"author", "dashboard_id":dashboard.id,
        "connection_id":shared_id, "connection_owner_id":SCHEMII_CONNECTION_OWNER_ID,
        "can_export":False, "can_drill":False}
    db_grant = {"role_id":"east", "owner_id":SCHEMII_CONNECTION_OWNER_ID,
                "connection_id":shared_id}
    state = {"grant":True, "viewer_author":False, "active":True, "actor":"viewer"}
    def capabilities(actor):
        if actor == "author" or state["viewer_author"]:
            return ["schemer:access", "schemer:author"]
        return ["schemer:access"] if actor == "viewer" else []
    auth = NS(enabled=True, capabilities=capabilities, resolve=lambda token:
              {"id":state["actor"], "disabled":False} if state["active"] else None,
              user=lambda actor:{"disabled":False}, audit=lambda *args:None,
              dashboard_grants=lambda actor:[deepcopy(grant)] if actor == "viewer" and state["grant"] else [],
              connection_grants=lambda actor:[deepcopy(db_grant)] if actor == "viewer" and state["grant"] else [])
    from test_shared_report_access import report_store
    auth.store = report_store(auth)
    def actor_roles(actor):
        roles = {}
        for key, grants in (("dashboards", auth.dashboard_grants(actor)),
                            ("connections", auth.connection_grants(actor))):
            for grant in grants:
                role = roles.setdefault(grant["role_id"], dict(
                    capabilities=auth.capabilities(actor), dashboards=[], connections=[]))
                role[key].append({k:v for k,v in grant.items() if k != "role_id"})
        return roles or {"private": dict(capabilities=auth.capabilities(actor), dashboards=[], connections=[])}
    auth.store.lock = RLock()
    auth.store.memory_actor_roles = actor_roles
    calls=[]
    class Console:
        def reserve_read_target(self, actor, **kwargs):
            calls.append(("reserve", actor, kwargs))
            return NS(id="cex_"+"c"*32)
        def run(self, actor, execution_id, **kwargs):
            calls.append(("run", actor, kwargs))
        def get_owned(self, actor, execution_id):
            return NS(status="succeeded", results=[NS(id="res_"+"d"*32)], updated_at=datetime.now(timezone.utc))
        def page(self, actor, unused, execution_id, result_id, cursor, **kwargs):
            calls.append(("page", actor, {}))
            return NS(model_dump=lambda **kwargs:{"rows":[[7, "East"]],
                "columns":[{"name":"count"},{"name":"region"}],
                "nextCursor":None, "truncated":False})
        def close_result(self, actor, unused, execution_id, result_id):
            calls.append(("close", actor, {}))
        def cancel(self, actor, unused, execution_id):
            calls.append(("cancel", actor, {}))
    live = NS(fingerprint="live", relationships=[], tables=[NS(name="sales", columns=[
        PostgresColumn(name=name, ordinal=i, data_type="text", nullable=True)
        for i, name in enumerate(("region", "secret"), 1)])])
    state["readable"] = {("sales", "region")}
    services = NS(models=models, dashboards=dashboards, connections=Connections(),
                  console=Console(), model_catalogs=ModelCatalogs(),
                  postgres=NS(introspect=lambda *args: live,
                              introspect_readable=lambda *args: (live, set(state["readable"]))),
                  admin_config=NS(ai=AiPolicy(),console=NS(maximum_statements_per_run=20)))
    request = NS(app=NS(state=NS(services=services, auth=auth)),
                 cookies={"schemii_session":"session"})
    return NS(request=request, services=services, state=state, dashboard=dashboard,
              model=model, calls=calls)


def _chat(report, owner="viewer"):
    store = ConversationStore(None, AiPolicy(), "schemer", "dashboardId")
    service = Conversations(store, None, report.services, ai_tools)
    chat = service.create(owner, {"dashboardId": report.dashboard.id,
        "providerId":"provider", "aiModelId":"model"}, report.request)
    return service, chat


def test_viewer_chat_is_dashboard_scoped_and_revocation_hides_history(report):
    service, chat = _chat(report)
    snapshot = service.snapshot("viewer", chat["id"], report.request)
    assert snapshot["permissions"] == {"edit":False, "export":False, "drill":False}
    assert "update_dashboard" not in snapshot["availableActions"]
    assert [item["id"] for item in service.list("viewer", None, report.request)] == [chat["id"]]
    report.state["viewer_author"] = True  # Global author role does not grant this dashboard.
    assert "update_dashboard" not in service.snapshot("viewer", chat["id"], report.request)["availableActions"]
    report.state["grant"] = False
    assert service.list("viewer", None, report.request) == []
    with pytest.raises(ApiProblem):
        service.snapshot("viewer", chat["id"], report.request)
    with pytest.raises(ApiProblem):
        service.list("viewer", report.dashboard.id, report.request)


def test_viewer_get_dashboard_lists_only_exposed_filter_inputs(report):
    scope = ai_tools.authorize(report.services,"viewer",report.dashboard.id,report.request)
    summary = ai_tools.execute_action(scope,"viewer",report.dashboard.id,
        {"operation":"get_dashboard","args":{}})
    assert summary["filterScopes"] == [{"id":"region", "label":"Region",
        "alternatives":[{"id":"region_one", "label":"One region",
            "inputs":[{"id":"region_value", "label":"Choose region", "type":"text"}]}]}]
    assert "modelFields" not in summary
    assert "secret_input" not in str(summary)
    report.state["readable"].clear()
    assert ai_tools.execute_action(scope, "viewer", report.dashboard.id,
        {"operation": "get_dashboard", "args": {}})["filterScopes"] == []


def test_viewer_plan_keeps_repetition_notice_without_source_paths(report, monkeypatch):
    plan = {"sql": "private_sql", "warnings": ["private_source"], "parameterValues": {"x": "private_value"},
            "outputLabels": ["Sales"], "repetitionDiagnostics": [{
                "code": "measure_repetition", "outputIndex": 0,
                "measure": {"aggregate": "sum", "label": "Sales", "table": "private_alias"},
                "relationships": [{"path": ["private_path"]}]}]}
    monkeypatch.setattr(ai_tools, "tile_plan", lambda *args, **kwargs: (report.model, plan))
    scope = ai_tools.authorize(report.services, "viewer", report.dashboard.id, report.request)
    result = ai_tools.execute_action(scope, "viewer", report.dashboard.id,
        {"operation": "plan_tile", "args": {"tileId": "sales"}})
    assert "private_" not in str(result)
    assert result["plan"]["repetitionDiagnostics"][0]["measure"] == {"aggregate": "sum", "label": "Sales"}


def test_viewer_cannot_edit_selected_dashboard_even_with_automatic_mode(report):
    scope = ai_tools.authorize(report.services, "viewer", report.dashboard.id, report.request)
    body = {**report.dashboard.model_dump(mode="json", by_alias=True,
        exclude={"id","owner_id","revision","created_at","updated_at"}),
        "expectedRevision":report.dashboard.revision, "name":"Changed"}
    action = ai_tools.validate_action({"operation":"update_dashboard","args":body})
    with pytest.raises(ApiProblem) as error:
        ai_tools.execute_action(scope,"viewer",report.dashboard.id,action)
    assert error.value.status_code == 403
    assert report.services.dashboards.get("author",report.dashboard.id).name == "Sales"


def test_author_can_edit_owned_dashboard_with_current_revision(report):
    report.state["actor"] = "author"
    scope = ai_tools.authorize(report.services, "author", report.dashboard.id, report.request)
    assert scope.permissions["edit"]
    assert "update_dashboard" in ai_tools.available_actions(report.services,"author",report.dashboard.id,report.request)
    body = {**report.dashboard.model_dump(mode="json", by_alias=True,
        exclude={"id","owner_id","revision","created_at","updated_at"}),
        "expectedRevision":report.dashboard.revision, "name":"Updated"}
    receipt = ai_tools.execute_action(scope,"author",report.dashboard.id,
        {"operation":"update_dashboard","args":body})
    assert receipt == {"status":"succeeded","dashboardId":report.dashboard.id,
                       "dashboardRevision":2,"name":"Updated"}
    assert report.services.dashboards.get("author",report.dashboard.id).name == "Updated"


def test_viewer_executes_bounded_tile_under_own_identity(report, monkeypatch):
    scope = ai_tools.authorize(report.services,"viewer",report.dashboard.id,report.request)
    monkeypatch.setattr(ai_tools,"tile_plan",lambda services, owner, dashboard, tile_id, **kwargs:
        (NS(connection_id="pg_"+"b"*32,database="sales",namespace="public"),
         {"sql":"SELECT 7", "outputLabels": ["Sales", "Region"]}))
    result = ai_tools.execute_action(scope,"viewer",report.dashboard.id,
        {"operation":"execute_tile","args":{"tileId":"tile-1"}})
    assert result["sample"]["rows"] == [[7,"East"]]
    assert result["sample"]["columns"] == [{"name": "Sales"}, {"name": "Region"}]
    assert result["sample"]["sampling"]["returnedRows"] == 1
    assert [actor for _, actor, _ in report.calls] == ["viewer"]*4
    assert report.calls[0][2]["connection_access"] is scope.services.report_access or report.calls[0][2]["connection_access"].actor == "viewer"
    report.state["grant"] = False
    with pytest.raises(ApiProblem):
        ai_tools.execute_action(scope,"viewer",report.dashboard.id,
            {"operation":"execute_tile","args":{"tileId":"tile-1"}})


def test_viewer_value_lookup_requires_exposed_optional_filter(report):
    scope = ai_tools.authorize(report.services,"viewer",report.dashboard.id,report.request)
    with pytest.raises(ApiProblem) as error:
        ai_tools.execute_action(scope,"viewer",report.dashboard.id,
            {"operation":"parameter_values","args":{"scopeId":"private",
                "alternativeId":"one","parameterId":"value"}})
    assert error.value.status_code == 403
    assert ai_tools.ACTIONS["drill_tile"]["requiresDrill"] is True
    assert "drill_tile" not in ai_tools.available_actions(report.services,"viewer",report.dashboard.id,report.request)


@pytest.mark.parametrize("row, headings", [(["East", 3], ["value", "count"]),
                                          ([7, "East", 3], ["value", "label", "count"])])
def test_viewer_value_lookup_uses_granted_model_and_exposed_input(report, monkeypatch, row, headings):
    captured = {}
    def catalog(services, owner, model, **kwargs):
        captured["source"] = (owner, model.connection_id, model.connection_owner_id)
        return {"tables": [{"name": "sales", "columns": [{"name": "region"}]}]}
    monkeypatch.setattr(ai_tools, "model_catalog", catalog)
    def plan(catalog, model, body):
        captured["request"] = body
        return {"sql":"SELECT region"}
    monkeypatch.setattr(ai_tools,"domain_query",plan)
    monkeypatch.setattr(report.services.console, "page", lambda *args, **kwargs: {
        "columns": [{"name": f"private_sales.{key}"} for key in headings],
        "rows": [row], "truncated": False})
    scope = ai_tools.authorize(report.services,"viewer",report.dashboard.id,report.request)
    action = {"operation": "parameter_values", "args": {"scopeId": "region",
              "alternativeId": "region_one", "parameterId": "region_value"}}
    result = ai_tools.execute_action(scope, "viewer", report.dashboard.id, action)
    assert result["sample"]["rows"] == [row]
    assert result["sample"]["columns"] == [{"name": name} for name in headings]
    assert "private_" not in str(result)
    assert captured["source"][0] == "viewer"
    assert captured["source"][2] == SCHEMII_CONNECTION_OWNER_ID
    assert captured["request"].scope_id == "region"

    def failed_lookup(*args, **kwargs):
        raise ApiProblem(422, "private_code", "private_failure", details={"sql": "private_sql"})

    monkeypatch.setattr(ai_tools, "_sample_plan", failed_lookup)
    with pytest.raises(ApiProblem) as failure:
        ai_tools.execute_action(scope, "viewer", report.dashboard.id, action)
    assert failure.value.code == "report_parameter_lookup_failed"
    assert not failure.value.details and "private_" not in failure.value.message


def test_viewer_http_access_is_narrow():
    rights = ["schemer:access"]
    assert permits_api("/api/v1/schemer/ai/chats/chat_123/messages","POST",rights)
    assert permits_api("/api/v1/ai/status","GET",rights)
    assert permits_api("/api/v1/ai/credentials/openai","POST",rights)
    assert not permits_api("/api/v1/connections","GET",rights)
    assert not permits_api("/api/v1/schemoo/ai/chats","GET",rights)
    assert not permits_api("/api/v1/schemer/dashboards/dashboard_123","PUT",rights)


def test_temporary_filter_and_drill_values_are_removed_from_receipts():
    action = {"operation":"drill_tile", "args":{"tileId":"chart-1",
        "selections":{"region":{"active":True,"values":{"name":"Private East"}}},
        "selection":{"dimensions":[{"table":"sales","column":"name","value":"Private East"}],
                     "measureIndex":0}}}
    assert ai_tools.receipt_action(action) == {"operation":"drill_tile","args":{"tileId":"chart-1"}}


def test_revocation_during_provider_turn_releases_capacity_without_saving_reply(report):
    service, chat = _chat(report)
    class Runtime:
        def require_available_model(self, *args):
            return None
        def run(self, *args, **kwargs):
            report.state["grant"] = False
            return NS(text="Private answer", tool_calls=[])
    service.runtime = Runtime()
    turn = service.send("viewer", chat["id"], {"text":"Summarize the report",
        "expectedRevision":chat["revision"]}, report.request)
    service.run("viewer", chat["id"], turn["turnId"])
    persisted = service.store.get("viewer", chat["id"])
    assert persisted["status"] == "failed"
    assert "Private answer" not in str(persisted)
    assert service.active == {}


def test_revocation_before_background_turn_starts_releases_capacity(report):
    service, chat = _chat(report)
    class Runtime:
        def require_available_model(self, *args):
            return None
    service.runtime = Runtime()
    turn = service.send("viewer", chat["id"], {"text":"Summarize the report",
        "expectedRevision":chat["revision"]}, report.request)
    report.state["grant"] = False
    service.run("viewer", chat["id"], turn["turnId"])
    assert service.store.get("viewer",chat["id"])["status"] == "failed"
    assert service.active == {}


def test_revocation_write_failure_still_releases_capacity(report, monkeypatch):
    service, chat = _chat(report)
    service.runtime = NS(require_available_model=lambda *args: None, cancel=lambda *args: None)
    turn = service.send("viewer", chat["id"], {"text": "Summarize the report",
        "expectedRevision": chat["revision"]}, report.request)
    report.state["grant"] = False

    def unavailable(*args, **kwargs):
        raise RuntimeError("revocation write failed")

    with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="revocation write failed"):
        patch.setattr(service.store, "update", unavailable)
        service.run("viewer", chat["id"], turn["turnId"])
    assert not service.active
    report.state["grant"] = True
    assert service.snapshot("viewer", chat["id"], report.request)["progress"]["state"] == "failed"
    assert service.cancel("viewer", chat["id"], report.request)["status"] == "idle"


@pytest.mark.parametrize("count", [1, 50])
def test_history_and_snapshot_prepare_once_per_dashboard_per_request(report, monkeypatch, count):
    service, chat = _chat(report)
    for i in range(1, count):
        service.store.create("viewer", {**chat, "id": f"chat_{i}"})
    calls = []
    prepare = ai_tools.prepare_dashboard

    def measured(request, owner, dashboard):
        calls.append((owner, dashboard))
        return prepare(request, owner, dashboard)

    monkeypatch.setattr(ai_tools, "prepare_dashboard", measured)
    dashboard = report.dashboard.id
    for subject in (dashboard, None):
        assert len(service.list("viewer", subject, report.request)) == count
        assert calls == [("viewer", dashboard)]
        calls.clear()
    snapshot = service.snapshot("viewer", chat["id"], report.request)
    assert not snapshot["permissions"]["drill"] and "drill_tile" not in snapshot["availableActions"]
    assert calls == [("viewer", dashboard)]
    report.state["grant"] = False
    assert service.list("viewer", None, report.request) == []
    with pytest.raises(ApiProblem):
        service.snapshot("viewer", chat["id"], report.request)
    assert calls == [("viewer", dashboard)] * 3
