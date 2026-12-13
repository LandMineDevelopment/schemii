"""Shared reports preserve actor identity and never inherit author credentials."""
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.api.errors import ApiProblem, install_api_error_handlers
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID, PostgresConnectionCreate, PostgresConnectionUpdate
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import InMemoryConnectionRepository
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.postgres import PostgresColumn
from schemii.schemer import ai_tools, dashboard_routes, routes
from schemii.schemer.access import available_dashboards, prepare_dashboard
from schemii.schemer.dashboard_models import DashboardCreate, DashboardUpdate
from schemii.schemer.dashboard_store import InMemoryDashboardRepository, DashboardNotFoundError
from schemii.schemoo.catalog import ModelCatalogs
from schemii.schemoo.models import ModelCreate, ModelUpdate
from schemii.schemoo.service import document, load_model
from schemii.schemoo.store import InMemoryModelRepository, ModelNotFoundError


def report_store(auth):
    """Adapt the injected test authority to the report store read."""
    return NS(factory=None, memory_report_grants=lambda *args: _service_grants(auth, *args))


def _service_grants(auth, actor, token, dashboard_id):
    user = auth.resolve(token) if token is not None else auth.user(actor)
    if not user or user.get("disabled") or (token is not None and user.get("id") != actor):
        return None
    has_access = "schemer:access" in auth.capabilities(actor)
    connections = {(c["role_id"], c["owner_id"], c["connection_id"]) for c in auth.connection_grants(actor)}
    return [
        dict(g, has_access=has_access,
             connected=(g["role_id"], g["connection_owner_id"], g["connection_id"]) in connections)
        for g in auth.dashboard_grants(actor) if g["dashboard_id"] == dashboard_id
    ]


@pytest.fixture
def shared():
    uses = []
    class Connections(ConnectionService):
        @contextmanager
        def use(self, owner, key):
            uses.append((owner, key))
            with super().use(owner, key) as connection:
                yield connection

    connections = Connections(InMemoryConnectionRepository(), ())
    author = connections.create("admin", PostgresConnectionCreate(
        name="Sales author", host="postgres", database="sales", username="author"))
    assigned = connections.create_schemii_owned(PostgresConnectionCreate(
        name="Sales viewer", host="postgres", database="sales", username="east", password="synthetic"))
    models, dashboards = InMemoryModelRepository(), InMemoryDashboardRepository()
    model = models.create('admin', ModelCreate(name='Sales', connection_id=author.id,
        database='sales', namespace='public', definition={'root':'sales','nodes':[{'id':'sales','table':'sales','label':'Sales'}]}))
    dashboard = dashboards.create('admin', DashboardCreate(name='Sales',model_id=model.id,model_revision=1))
    grant = dict(role_id='east',owner_id='admin',dashboard_id=dashboard.id,connection_id=assigned.id,
                 connection_owner_id=SCHEMII_CONNECTION_OWNER_ID,can_export=False,can_drill=False)
    db_grant = dict(role_id='east',owner_id=SCHEMII_CONNECTION_OWNER_ID,connection_id=grant['connection_id'])
    auth = NS(enabled=True, is_admin=lambda actor:False, capabilities=lambda actor:['schemer:access'] if actor == 'viewer' else [], audit=lambda *args:None, user=lambda actor: {'disabled':False},
              dashboard_grants=lambda actor: [deepcopy(grant)] if actor=='viewer' else [],
              connection_grants=lambda actor: [deepcopy(db_grant)])
    auth.store = report_store(auth)
    calls=[]
    console=NS(reserve_read_target=lambda actor, **kwargs: calls.append((actor,kwargs)),
               run=lambda actor, execution_id, **kwargs: calls.append((actor,kwargs)))
    services=NS(models=models,dashboards=dashboards,connections=connections,postgres=NS(),console=console,model_catalogs=ModelCatalogs())
    request=NS(app=NS(state=NS(services=services,auth=auth)))
    return NS(request=request,services=services,model=model,dashboard=dashboard,grant=grant,
              db_grant=db_grant,auth=auth,uses=uses,calls=calls)


def test_shared_report_keeps_viewer_as_execution_owner_and_uses_only_assigned_profile(shared):
    dashboard, scoped, permissions=prepare_dashboard(shared.request,'viewer',shared.dashboard.id)
    model=load_model(scoped,'viewer',shared.model.id,shared.model.revision)
    assert model.connection_id==shared.grant['connection_id']
    assert model.connection_owner_id==SCHEMII_CONNECTION_OWNER_ID
    assert shared.services.models.get('admin',model.id).connection_id!=model.connection_id
    assert shared.services.models.get('admin',model.id).connection_owner_id=='admin'
    with scoped.connections.use('viewer',model.connection_id) as target:
        assert target.username=='east'
    scoped.console.reserve_read_target('viewer',connection_id=model.connection_id, database=model.database)
    scoped.console.run('viewer','execution')
    assert all(actor=='viewer' and kwargs['connection_access'] is scoped.report_access for actor,kwargs in shared.calls)
    assert permissions=={'edit':False,'export':False,'drill':False}
    assert [d.id for d in available_dashboards(shared.request,'viewer')]==[dashboard.id]
    assert available_dashboards(shared.request,'stranger')==[]
    with pytest.raises(ModelNotFoundError): scoped.models.get('viewer','another-model')
    with pytest.raises(ApiProblem): scoped.connections.get('viewer',shared.model.connection_id)


@pytest.mark.parametrize('action',['export','drill'])
def test_sensitive_actions_require_explicit_grant(shared,action):
    with pytest.raises(ApiProblem) as denied:
        prepare_dashboard(shared.request,'viewer',shared.dashboard.id,**{action:True})
    assert denied.value.status_code==403
    shared.grant['can_'+action]=True
    assert prepare_dashboard(shared.request,'viewer',shared.dashboard.id,**{action:True})[2][action]


def test_database_and_report_grants_must_come_from_same_role(shared):
    shared.db_grant['role_id']='different-role'
    with pytest.raises(ApiProblem,match='no longer'):
        prepare_dashboard(shared.request,'viewer',shared.dashboard.id)


def test_actions_and_rechecks_are_bound_to_one_role(shared):
    grant = {**shared.grant, "can_export": True}
    other = {**shared.grant, "role_id": "west", "can_drill": True}
    shared.auth.dashboard_grants = lambda actor: [grant, other]
    shared.auth.connection_grants = lambda actor: [shared.db_grant, {**shared.db_grant, "role_id": "west"}]
    args = shared.request, "viewer", shared.dashboard.id
    _, scoped, permissions = prepare_dashboard(*args, export=True)
    assert permissions == {"edit": False, "export": True, "drill": False}
    assert prepare_dashboard(*args, drill=True)[2] == {"edit": False, "export": False, "drill": True}
    with pytest.raises(ApiProblem) as denied:
        prepare_dashboard(*args, export=True, drill=True)
    assert denied.value.code == "report_action_forbidden"
    other["can_export"] = True
    grant["can_export"] = False
    with pytest.raises(ApiProblem) as denied:
        scoped.report_access.check()
    assert denied.value.code == "report_access_revoked"


@pytest.mark.parametrize("conflict,code", [(False, "report_access_revoked"), (True, "report_access_ambiguous")])
def test_role_change_while_fetching_discards_the_pending_page(shared, conflict, code):
    import asyncio
    from hashlib import sha256
    from threading import Event
    from time import time

    from schemii.common.auth.service import AuthService
    from schemii.schemer.streaming import events
    from test_schemer_streaming import Console

    auth = AuthService(enabled=True, setup_token="unused")
    shared.request.app.state.auth = auth
    shared.request.cookies = {"schemii_session": "test-session"}
    with auth.store.transaction(write=True) as state:
        state["users"]["viewer"] = dict(id="viewer", username="viewer", display_name="Viewer",
                                        is_admin=False, disabled=False)
        state["sessions"][sha256(b"test-session").hexdigest()] = dict(user_id="viewer", expires_at=time() + 60)
        state["roles"]["east"] = dict(id="east", user_ids=["viewer"], capabilities=["schemer:access"],
                                      dashboards=[shared.grant], connections=[shared.db_grant])
    console = shared.services.console = Console([[["visible"]], [["withheld"]]])
    blocked, release = Event(), Event()
    fetch = console.page

    def page(*args, **kwargs):
        if args[-1] is not None:
            blocked.set()
            assert release.wait(2)
        return fetch(*args, **kwargs)

    console.page = page
    console.run = lambda *args, **kwargs: None
    _, scoped, _ = prepare_dashboard(shared.request, "viewer", shared.dashboard.id)
    model = scoped.models.get("viewer", shared.model.id)

    async def stream():
        tiles = [{"tileId": "sales", "plan": {"sql": "select 1"}}]
        return [event async for event in events(scoped, "viewer", model, tiles)]

    async def run():
        pending = asyncio.create_task(stream())
        try:
            assert await asyncio.to_thread(blocked.wait, 2)
            with auth.store.transaction(write=True) as state:
                if conflict:
                    west = deepcopy(state["roles"]["east"])
                    west["id"] = "west"
                    west["dashboards"][0]["connection_id"] = west["connections"][0]["connection_id"] = "pg_" + "c" * 32
                    state["roles"]["west"] = west
                else:
                    state["roles"]["east"]["connections"].clear()
        finally:
            release.set()
        return await pending

    frames = asyncio.run(run())
    assert [frame["rows"] for frame in frames if frame["type"] == "rows"] == [[["visible"]]]
    assert frames[-2]["code"] == code and frames[-1]["type"] == "end"
    assert console.cancelled and console.closed == ["result"]


def test_mismatched_database_and_ambiguous_profiles_fail_closed(shared):
    shared.services.connections.update_schemii_owned(shared.grant['connection_id'],
        PostgresConnectionUpdate(expected_revision=1, database="other"))
    with pytest.raises(ApiProblem,match='must target'):
        prepare_dashboard(shared.request,'viewer',shared.dashboard.id)
    shared.auth.dashboard_grants=lambda actor:[shared.grant,{**shared.grant,'connection_id':shared.model.connection_id}]
    with pytest.raises(ApiProblem,match='different connections'):
        prepare_dashboard(shared.request,'viewer',shared.dashboard.id)


def test_revocation_disable_and_rotation_invalidate_bound_access(shared):
    _, scoped, _=prepare_dashboard(shared.request,'viewer',shared.dashboard.id)
    # Stored grants are copied; later mutations cannot modify the issued capability.
    shared.grant['can_export']=True
    with pytest.raises(ApiProblem,match='changed'): scoped.report_access.check()
    shared.grant['can_export']=False
    shared.auth.user=lambda actor:None
    with pytest.raises(ApiProblem,match='removed'): scoped.report_access.check()


@pytest.mark.parametrize("change", ["role", "dashboard", "session", "actor", "profile", "owner"])
def test_shared_report_rechecks_viewer_and_exact_source_after_wait(shared, monkeypatch, change):
    shared.request.cookies = {"schemii_session": "viewer-session"}
    shared.auth.resolve = lambda token: {"id": "viewer"}
    _, scoped, _ = prepare_dashboard(shared.request, "viewer", shared.dashboard.id)
    use = shared.services.connections.use

    @contextmanager
    def delayed(owner, key):
        with use(owner, key) as target:
            if change == "role":
                shared.db_grant["role_id"] = "other"
            elif change == "dashboard":
                shared.auth.dashboard_grants = lambda actor: []
            elif change == "session":
                shared.auth.resolve = lambda token: None
            elif change == "actor":
                shared.auth.resolve = lambda token: {"id": "another-viewer"}
            elif change == "profile":
                shared.services.connections.update_schemii_owned(key,
                    PostgresConnectionUpdate(expected_revision=1, name="Changed"))
            else:
                target = target.model_copy(update={"owner_id": "another-owner"})
            yield target

    monkeypatch.setattr(shared.services.connections, "use", delayed)
    with pytest.raises(ApiProblem) as denied:
        with scoped.connections.use("viewer", shared.grant["connection_id"]):
            pytest.fail("A stale report capability reached the target")
    assert denied.value.status_code in {403, 409}


def test_report_denied_before_claim_retires_reservation(shared):
    _, scoped, _ = prepare_dashboard(shared.request, "viewer", shared.dashboard.id)
    cancelled = []
    shared.services.console.cancel = lambda *args: cancelled.append(args)
    shared.auth.dashboard_grants = lambda actor: []
    with pytest.raises(ApiProblem, match="changed"):
        scoped.console.run("viewer", "reserved")
    assert cancelled == [("viewer", None, "reserved")] and not shared.calls


@pytest.mark.parametrize("identity", ["admin", "other", None])
def test_author_session_is_checked_after_product_use_wait(shared, identity):
    from schemii.schemer.access import OwnerReportAccess

    shared.auth.capabilities = lambda actor: ["schemer:access", "schemer:author"]
    shared.auth.resolve = lambda token: {"id": "admin"}
    connections = shared.services.connections
    use = connections.use

    @contextmanager
    def delayed(owner, key):
        with use(owner, key) as target:
            shared.auth.resolve = lambda token: {"id": identity} if identity else None
            yield target

    connections.use = delayed
    access = OwnerReportAccess(shared.services, shared.auth, "admin", shared.dashboard.id, "session")
    if identity == "admin":
        with access.use("admin", shared.model.connection_id) as target:
            assert target.owner_id == "admin"
            # A later statement re-enters get(), without acquiring another use lock.
            shared.auth.resolve = lambda token: {"id": "other"}
            with pytest.raises(ApiProblem) as denied:
                access.get("admin", shared.model.connection_id)
            assert denied.value.code == "report_access_revoked"
    else:
        with pytest.raises(ApiProblem) as denied:
            with access.use("admin", shared.model.connection_id):
                pytest.fail("An expired author session reached the target")
        assert denied.value.status_code == 403


def test_shared_catalog_hides_forbidden_columns_and_relationships(shared):
    columns = [PostgresColumn(name=name, ordinal=i, data_type="integer", nullable=False)
               for i, name in enumerate(("id", "secret"), 1)]
    partial = NS(columns=["id", "secret"], validated=True)
    sales = NS(name="sales", columns=columns, primary_key=partial,
               unique_constraints=[partial, NS(columns=["id"], validated=True)])
    links = [NS(name=name, source_namespace="public", target_namespace="public",
                source_table="sales", target_table="sales", source_columns=[source], target_columns=[target])
             for name, source, target in (("visible", "id", "id"), ("hidden_source", "secret", "id"),
                                          ("hidden_target", "id", "secret"))]
    live = NS(tables=[sales, NS(name="hidden", columns=columns)], relationships=links, fingerprint="live")
    shared.services.postgres = NS(introspect_readable=lambda *args: (live, {("sales", "id")}))
    _, scoped, _ = prepare_dashboard(shared.request, "viewer", shared.dashboard.id)
    connection_id = shared.grant["connection_id"]
    visible = scoped.model_catalogs.get(scoped, "viewer", connection_id, "public")
    assert shared.uses == [(SCHEMII_CONNECTION_OWNER_ID, connection_id)]
    assert visible["tables"] == [{"name": "sales", "columns": [columns[0].model_dump(by_alias=True)],
                                  "primaryKey": [], "uniqueKeys": [["id"]]}]
    assert [link["name"] for link in visible["relationships"]] == ["visible"]


def test_shared_catalog_rechecks_grant_after_target_read(shared):
    def read(*args):
        shared.db_grant["role_id"] = "another-role"
        return NS(tables=[], relationships=[], fingerprint="live"), set()

    shared.services.postgres = NS(introspect_readable=read)
    _, scoped, _ = prepare_dashboard(shared.request, "viewer", shared.dashboard.id)
    with pytest.raises(ApiProblem) as denied:
        scoped.model_catalogs.get(scoped, "viewer", shared.grant["connection_id"], "public")
    assert denied.value.code == "report_access_revoked"


@pytest.fixture
def report_api(shared):
    """Mount the real routes, grant resolver, repositories and compiler on a restricted catalog."""
    services = shared.services
    columns = [{"name": "region", "dataType": "text"}, {"name": "name", "dataType": "text"},
               {"name": "amount", "dataType": "integer"}, {"name": "private_column", "dataType": "text"}]
    tables = [{"name": "sales", "columns": columns}]
    live = NS(fingerprint="live", relationships=[], tables=[NS(name="sales", columns=[
        PostgresColumn(**column, ordinal=i, nullable=True) for i, column in enumerate(columns, 1)])])
    shared.readable = {("sales", c["name"]) for c in columns[:-1]}
    services.postgres = NS(introspect=lambda *args: live,
                           introspect_readable=lambda *args: (live, set(shared.readable)))
    shared.actor = "viewer"
    shared.auth.resolve = lambda token: {"id": shared.actor}
    # Even authors of other reports get the viewer projection for this grant.
    shared.auth.capabilities = lambda actor: ["schemer:access", "schemer:author"]
    binding = {"table": "s", "column": "region"}
    definition = {"root": "s", "sourceContract": {"tables": tables}, "nodes": [
        {"id": "s", "table": "sales", "label": "Sales"},
        {"id": "calc", "table": "sales", "label": "Totals", "derivation": {
            "kind": "row", "source": "s", "outputs": [
                {"id": "twice", "label": "Double", "operation": "add", "column": "amount",
                 "operand": "amount", "conditions": [{**binding, "value": "private_calculation"}]}]}}],
        "scopes": [
            {"id": "regions", "label": "Regions", "kind": "required", "alternatives": [
                {"id": "choose", "label": "Choose", "inputs": [
                    {"id": "region", "label": "Region", "defaultValue": ["East"],
                     "domain": {"nodeId": "s", "table": "private_hint", "column": "region", "labelColumn": "name"}}],
                 "conditions": [{**binding, "operator": "in", "parameterId": "region"}]}]},
            {"id": "fixed", "kind": "conditional", "requirement": "optional", "alternatives": [
                {"id": "one", "label": "Active", "conditions": [{**binding, "value": "private_fixed"}]}]},
            {"id": "private_tile", "kind": "conditional", "alternatives": [{"id": "one"}]},
            {"id": "private_unlisted", "kind": "required", "requirement": "optional",
             "alternatives": [{"id": "one"}]}]}
    shared.model = services.models.create("admin", ModelCreate(
        name="Sales", connection_id=shared.model.connection_id, database="sales", namespace="public",
        definition=definition, catalog_fingerprint="private_baseline",
        layout={"positions": [{"id": "private_layout", "x": 1, "y": 2}]},
        explore={"selections": {"regions": {"values": {"region": "private_explore"}}}}))
    shared.dashboard = services.dashboards.create("admin", DashboardCreate(
        name="Sales", model_id=shared.model.id, model_revision=1, optional_filters=["fixed"],
        selections={"regions": {"values": {"region": ["East"], "old": "private_input"}},
                    "private_removed": {"values": {"removed": "private_removed"}}},
        tiles=[{"id": "sales", "title": "Sales", "kind": "detail",
                "detailFields": [{"table": "calc", "column": "twice"}],
                "reportFilters": [{"conditions": [{**binding, "value": "private_predicate"}]}]}]))
    shared.grant["dashboard_id"] = shared.dashboard.id
    app = FastAPI()
    app.state.services, app.state.auth = services, shared.auth
    app.include_router(routes.router)
    app.include_router(dashboard_routes.router)
    install_api_error_handlers(app)
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=shared.actor, authentication_source="local_prototype")
    shared.url = f"/api/v1/schemer/dashboards/{shared.dashboard.id}"
    with TestClient(app) as shared.client:
        yield shared


def test_library_batches_exact_grants_after_owned_reports_without_opening_sources(report_api, monkeypatch):
    report = report_api
    repo = report.services.dashboards
    body = DashboardCreate(name="Empty", model_id=report.model.id, model_revision=1)
    owned = repo.create("viewer", body)
    second = repo.create("admin", body)
    deleted = repo.create("admin", body)
    repo.delete("admin", deleted.id, 1)
    grants = [dict(report.grant, dashboard_id=deleted.id), dict(report.grant, owner_id="other"),
              dict(report.grant, dashboard_id=second.id), report.grant, dict(report.grant, role_id="other"),
              dict(report.grant, owner_id="viewer", dashboard_id=owned.id)]
    report.auth.dashboard_grants = lambda actor: grants
    monkeypatch.setattr(repo, "get", lambda *args: pytest.fail("per-grant document read"))
    url = "/api/v1/schemer/dashboards"
    entries = report.client.get(url + "?summary=true").json()["dashboards"]
    assert entries == [{"id": d.id, "name": d.name, "tileCount": len(d.tiles)}
                       for d in (owned, second, report.dashboard)]
    library = report.client.get(url).json()["dashboards"]
    assert library[0] == document(owned)
    assert library[1:] == [
        {"id": second.id, "name": "Empty", "revision": 1, "tiles": []},
        {"id": report.dashboard.id, "name": "Sales", "revision": 1,
         "tiles": [{"id": "sales", "title": "Sales", "kind": "detail"}]},
    ]
    report.auth.capabilities = lambda actor: ["schemer:access"]
    grants.clear()
    assert report.client.get(url + "?summary=true").json() == {"dashboards": []}
    assert not report.uses


def test_shared_context_serializes_only_dashboard_controls_and_preserves_owner_document(report_api):
    report = report_api
    library = report.client.get("/api/v1/schemer/dashboards")
    dashboard = report.client.get(report.url)
    source = report.client.get(report.url + "/context")
    for response in (library, dashboard, source):
        assert response.status_code == 200, response.text
        assert "private_" not in response.text
    assert dashboard.json()["selections"]["regions"]["values"] == {"region": ["East"]}
    assert dashboard.json()["tiles"][0]["detailFields"][0]["column"] == "twice"
    context = source.json()
    assert context["permissions"] == {"edit": False, "export": False, "drill": False}
    assert set(context["model"]) == {"id", "name", "database", "namespace", "revision", "definition"}
    assert set(context["model"]["definition"]) == {"scopes"}
    regions, fixed = context["model"]["definition"]["scopes"]
    assert regions["alternatives"] == [{"id": "choose", "label": "Choose",
        "inputs": [{"id": "region", "type": "text", "label": "Region",
                    "defaultValue": ["East"], "domain": {"hasLabel": True}}],
        "conditions": [{"operator": "in", "parameterId": "region"}]}]
    assert fixed["alternatives"][0]["conditions"] == [{"fixed": True}]
    paired = report.url + "/context?includeDashboard=true"
    report.uses.clear()
    assert report.client.get(paired).json() == {**context, "dashboard": dashboard.json()}
    assert report.uses == [(SCHEMII_CONNECTION_OWNER_ID, report.grant["connection_id"])]
    report.readable.remove(("sales", "name"))
    assert report.client.get(report.url + "/context").json()["model"]["definition"]["scopes"] == [fixed]
    restricted = report.client.get(paired).json()
    assert restricted["model"]["definition"]["scopes"] == [fixed]
    assert restricted["dashboard"]["selections"] == {}

    report.actor = "admin"
    owner = report.client.get(report.url + "/context").json()
    assert owner["permissions"]["edit"] and owner["model"] == document(report.model)
    owner_dashboard = report.client.get(report.url)
    assert report.client.get(paired).json() == {**owner, "dashboard": owner_dashboard.json()}
    assert report.services.models.get("admin", report.model.id) == report.model
    assert "private_predicate" in owner_dashboard.text


def test_paired_context_preserves_saved_selection_keys_for_author_and_viewer(report_api):
    report = report_api
    report.actor = "admin"
    report.services.admin_config = NS(console=NS(maximum_statements_per_run=20))
    definition = report.model.definition.model_copy(deep=True)
    # FastAPI's untyped encoder treats valid _sa-prefixed IDs as SQLAlchemy internals.
    scope = definition.scopes[0]
    scope.id = "_sales"
    option = scope.alternatives[0]
    option.inputs[0].id = option.conditions[0].parameterId = "_sample"
    model = report.services.models.update("admin", report.model.id, ModelUpdate(
        name="Sales", expected_revision=1, definition=definition))
    saved = report.client.put(report.url, json={
        "name": "Sales", "expectedRevision": 1, "modelId": model.id, "modelRevision": model.revision,
        "selections": {"_sales": {"values": {"_sample": ["West"], "old": "private_input"}}},
    })
    assert saved.status_code == 200, saved.text
    library = report.client.get("/api/v1/schemer/dashboards").json()["dashboards"]
    assert next(d for d in library if d["id"] == report.dashboard.id) == saved.json()
    for actor in ("admin", "viewer"):
        report.actor = actor
        detail = report.client.get(report.url).json()
        context = report.client.get(report.url + "/context").json()
        paired = report.client.get(report.url + "/context?includeDashboard=true").json()
        values = detail["selections"]["_sales"]["values"]
        assert values["_sample"] == ["West"]
        assert ("old" in values) == (actor == "admin")
        assert paired == {**context, "dashboard": detail}


def test_paired_direct_link_checks_current_grants_and_unpublished_model(report_api):
    report = report_api
    url = report.url + "/context?includeDashboard=true"
    report.services.models.update("admin", report.model.id, ModelUpdate(
        name="Sales", expected_revision=1, definition=report.model.definition))
    stale = report.client.get(url).json()
    assert stale["model"]["revision"] == 2 and stale["dashboard"]["modelRevision"] == 1
    assert stale["model"]["definition"]["scopes"] == [] and stale["dashboard"]["selections"] == {}
    grants = [report.grant, dict(report.grant, role_id="west", connection_id=report.model.connection_id)]
    report.auth.dashboard_grants = lambda actor: grants
    assert report.client.get(url).json()["error"]["code"] == "report_access_ambiguous"
    grants.clear()
    assert report.client.get(url).status_code == 404
    grants.append(report.grant)
    report.services.dashboards.delete("admin", report.dashboard.id, 1)
    assert report.client.get(url).status_code == 404


def test_dashboard_and_assistant_apply_current_grants_to_fields_and_saved_choices(report_api):
    report = report_api
    report.services.dashboards.update("admin", report.dashboard.id, DashboardUpdate(
        expected_revision=1, name="Sales", model_id=report.model.id, model_revision=1,
        optional_filters=["fixed", "private_removed"],
        selections={"regions": {"values": {"region": ["private_choice"]}},
                    "fixed": {"alternativeId": "private_removed"}},
        tiles=[{"id": "sales", "title": "Sales", "kind": "detail", "detailFields": [
            {"table": "s", "column": "private_column"}, {"table": "s", "column": "amount"}]}]))
    report.readable.remove(("sales", "name"))  # Revoke the label column of the regions domain.
    response = report.client.get(report.url)
    assert response.status_code == 200, response.text
    bundle = ai_tools.authorize(report.services, "viewer", report.dashboard.id, report.request)
    summary = ai_tools.execute_action(bundle, "viewer", report.dashboard.id,
        {"operation": "get_dashboard", "args": {}})
    for dashboard in (response.json(), summary["dashboard"]):
        assert "private_" not in str(dashboard)
        assert dashboard["selections"] == {} and dashboard["optionalFilters"] == ["fixed"]
        assert [field["column"] for field in dashboard["tiles"][0]["detailFields"]] == ["amount"]
    report.readable.clear()
    assert report.client.get(report.url).json()["tiles"][0]["detailFields"] == []
    report.actor = "admin"
    owner = report.client.get(report.url).text
    assert all(marker in owner for marker in ("private_column", "private_choice", "private_removed"))


def test_viewer_refresh_distinguishes_private_bindings_without_disclosing_them(report_api):
    report = report_api
    def scopes():
        return report.client.get(report.url + "/context").json()["model"]["definition"]["scopes"]

    before, fixed = scopes()
    definition = report.model.definition.model_copy(deep=True)
    choice = definition.scopes[0].alternatives[0]
    choice.conditions[0].column = "name"
    choice.inputs[0].domain.column, choice.inputs[0].domain.labelColumn = "name", "region"
    report.services.models.update("admin", report.model.id, ModelUpdate(
        name="Sales", expected_revision=1, definition=definition))
    report.services.dashboards.update("admin", report.dashboard.id, DashboardUpdate(
        expected_revision=1, name="Sales", model_id=report.model.id, model_revision=2,
        optional_filters=["fixed"]))
    after, unchanged = scopes()
    assert fixed == unchanged
    assert before.pop("bindingKey") != after.pop("bindingKey")
    assert before == after and "private_" not in str(after)


def test_shared_plan_compiles_calculation_without_serializing_predicates_or_source_drift(report_api):
    report = report_api
    url = report.url + "/tiles/sales/plan"
    response = report.client.post(url, json={"expectedRevision": 1})
    assert response.status_code == 200, response.text
    assert response.json()["outputLabels"] == ["Totals.Double"]
    assert "private_" not in response.text and "sql" not in response.json()
    report.actor = "admin"
    owner = report.client.post(url, json={"expectedRevision": 1}).json()
    assert "private_calculation" in owner["sql"] and "private_predicate" in owner["sql"]
    assert "East" in owner["sql"]
    report.actor = "viewer"
    report.readable.remove(("sales", "amount"))
    assert report.client.get(report.url).json()["tiles"][0]["detailFields"] == []
    failure = report.client.post(url, json={"expectedRevision": 1})
    assert failure.status_code == 422 and failure.json()["error"]["code"] == "model_source_drift"
    assert failure.json()["error"]["details"] == {} and "private_" not in failure.text


def test_viewer_plan_restores_hidden_saved_inputs_and_rejects_overrides(report_api):
    from schemii.schemoo.models import ParameterInput
    from schemii.schemoo.service import validate_model_definition

    report = report_api
    definition = report.model.definition.model_copy(deep=True)
    regions = definition.scopes[0]
    regions.requirement = "optional"
    regions.alternatives[0].inputs.append(ParameterInput(id="legacy", label="private_legacy"))
    scoped = NS(**vars(report.services))
    scoped.connections = report.services.connections.for_product("schemoo")
    catalog = scoped.model_catalogs.get(scoped, "admin", report.model.connection_id, "public")
    validate_model_definition(catalog, definition)
    report.services.models.update("admin", report.model.id, ModelUpdate(
        name="Sales", expected_revision=1, definition=definition))
    saved = report.services.dashboards.update("admin", report.dashboard.id, DashboardUpdate(
        expected_revision=1, name="Sales", model_id=report.model.id, model_revision=2,
        optional_filters=["regions", "fixed"], tiles=report.dashboard.tiles,
        selections={"regions": {"active": True, "values": {"region": ["East"], "legacy": "private_saved"}},
                    "fixed": {"active": False, "alternativeId": "private_removed"}}))
    selections = report.client.get(report.url).json()["selections"]
    assert "fixed" not in selections
    assert selections["regions"]["values"] == {"region": ["East"]}
    url = report.url + "/tiles/sales/plan"
    body = {"expectedRevision": saved.revision, "selections": selections}
    assert report.client.post(url, json=body).status_code == 200
    assert report.client.post(url, json={"expectedRevision": saved.revision}).status_code == 200
    selections["regions"]["values"]["region"] = ["West"]
    response = report.client.post(url, json=body)
    assert response.status_code == 200 and "private_" not in response.text
    bundle = ai_tools.authorize(report.services, "viewer", saved.id, report.request)
    action = {"operation": "plan_tile", "args": {"tileId": "sales", "selections": selections}}
    assert "private_" not in str(ai_tools.execute_action(bundle, "viewer", saved.id, action))
    selections["regions"]["values"]["legacy"] = "override"
    assert report.client.post(url, json=body).status_code == 403
    with pytest.raises(ApiProblem) as denial:
        ai_tools.execute_action(bundle, "viewer", saved.id, action)
    assert denial.value.status_code == 403
    assert report.services.dashboards.get("admin", saved.id) == saved


def test_report_cancellation_keeps_failed_receipts_private_and_still_stops_work():
    from dataclasses import replace
    from datetime import timedelta
    from schemii.common.metadata.models import LOCAL_PROTOTYPE_USER_ID as owner
    from schemii.schemii.console.service import ConsoleService
    from test_shared_query_executions import setup_target

    api, postgres, service, args = setup_target()
    access = api.app.state.services.connections.for_product("schemer")
    access.resource_id = "dashboard_test"
    complete = service.reserve_read_target(owner, connection_access=access, **args)
    service.run(owner, complete.id, connection_access=access)
    result = service.get_owned(owner, complete.id).results[0]
    service.close_result(owner, None, complete.id, result.id)
    receipt = service.reserve_read_target(owner, connection_access=access, **args)
    service._repository.fail(owner, receipt.id, code="private_code", message="private_diagnostic",
                             statement_index=0, cancelled=False, now=service._clock())
    path = f"/shared-test/query-executions/{receipt.id}"
    assert api.get(path).status_code == 403
    assert api.delete(path).json() == {"id": receipt.id, "status": "failed"}
    service = ConsoleService(repository=service._repository, connection_access=service._connections,
                             postgres=postgres, workspaces=service._workspaces)
    api.app.state.services = replace(api.app.state.services, console=service)
    now = service._clock()
    service._clock = lambda: now + service._result_ttl + timedelta(hours=2)
    assert service.get_owned(owner, receipt.id).error_message == "private_diagnostic"
    assert api.delete(path).json() == {"id": receipt.id, "status": "failed"}
    complete_path = f"/shared-test/query-executions/{complete.id}"
    page = f"{complete_path}/results/{result.id}"
    for url in (path, complete_path, page, page + "/export.csv", complete_path + "/activity"):
        assert api.get(url).status_code == 403
    assert api.delete(complete_path).json() == {"id": complete.id, "status": "succeeded"}
    pending = service.reserve_read_target(owner, connection_access=access, **args)
    assert api.delete(f"/shared-test/query-executions/{pending.id}").json() == {
        "id": pending.id, "status": "cancelled"}
    assert service.get_owned(owner, pending.id).status == "cancelled"
    ordinary = service.reserve_read_target(owner, **args)
    assert api.delete(f"/shared-test/query-executions/{ordinary.id}").json()["consoleId"] == args["console_id"]


def test_shared_parameter_lookup_uses_saved_domain_but_returns_only_results(report_api, monkeypatch):
    from schemii.schemer import service

    async def execute(services, actor, model, plan, limit, request):
        assert actor == "viewer" and model.connection_id == report_api.grant["connection_id"]
        assert '"name"' in plan["sql"] and '"region"' in plan["sql"]
        return {"rows": [["E", "East", 1]], "plan": plan, "rowLimit": limit,
                "elapsedMs": 1, "limitReached": False, "warnings": ["private_warning"]}

    monkeypatch.setattr(service, "execute_prepared", execute)
    url = report_api.url + "/parameter-values"
    body = {"expectedRevision": 1, "scopeId": "regions", "alternativeId": "choose",
            "parameterId": "region", "consoleId": "con_" + "a" * 32}
    result = report_api.client.post(url, json=body)
    assert result.json()["rows"] == [["E", "East", 1]]
    assert "plan" not in result.json() and "private_" not in result.text
    report_api.readable.remove(("sales", "name"))
    assert report_api.client.post(url, json=body).status_code == 403


def test_shared_lookup_hides_execution_diagnostics_only_for_viewers(report_api):
    console = report_api.services.console
    console.reserve_read_target = lambda *args, **kwargs: NS(id="lookup")
    console.get_owned = lambda *args: NS(status="failed", results=[], error_code="private_code",
                                        error_message="private_database_diagnostic")
    url = report_api.url + "/parameter-values"
    body = {"expectedRevision": 1, "scopeId": "regions", "alternativeId": "choose",
            "parameterId": "region", "consoleId": "con_" + "a" * 32}
    failure = report_api.client.post(url, json=body)
    assert failure.status_code == 422 and "private_" not in failure.text
    assert failure.json()["error"]["code"] == "report_parameter_lookup_failed"
    report_api.actor = "admin"
    assert "private_database_diagnostic" in report_api.client.post(url, json=body).text


def test_stranger_cannot_read_shared_dashboard(shared):
    with pytest.raises(DashboardNotFoundError): prepare_dashboard(shared.request,'stranger',shared.dashboard.id)


def test_legacy_person_owned_dashboard_grant_cannot_resolve(shared):
    shared.grant['connection_owner_id'] = 'admin'
    shared.db_grant['owner_id'] = 'admin'
    with pytest.raises(ApiProblem, match='Schemii-owned'):
        prepare_dashboard(shared.request,'viewer',shared.dashboard.id)
