"""Schemer's saved-model authority and short-lived report resource boundary."""

import asyncio
import threading
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from schemii.main import create_app, create_services
from schemii.common.api.errors import ApiProblem
from schemii.common.auth.service import AuthService, password_hash
from schemii.common.connections.models import PostgresConnectionCreate, SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.operations import TargetOperation
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.common.postgres.console import ConsoleResultColumn
from schemii.schemer.service import _materialize

CATALOG = {"namespace": "public", "database": "warehouse", "fingerprint": "one",
           "tables": [{"name": "people", "columns": [{"name": "id", "dataType": "uuid"}, {"name": "name", "dataType": "text"}]}],
           "relationships": [], "positions": []}
DEFINITION = {"root": "people", "nodes": [{"id": "people", "table": "people", "label": "People"}],
              "edges": [], "scopes": [], "exposedFields": [{"table": "people", "column": "name"}]}
EXPLORE = {"root": "people", "fields": [{"table": "people", "column": "name"}], "limit": 3}


class Console:
    def __init__(self):
        self.closed = []
        self.cancelled = False
        self.pages = []
        self.receipt = SimpleNamespace(id="execution", status="succeeded", error_code=None,
                                       error_message=None, results=[SimpleNamespace(id="result")])

    def reserve_read_target(self, owner, **kwargs):
        self.target = kwargs
        return self.receipt

    def run(self, owner, identifier, *, connection_access=None):
        pass

    def get_owned(self, owner, identifier):
        return self.receipt

    def page(self, owner, workspace, execution, result, cursor, *, connection_access=None):
        self.pages.append(cursor)
        return SimpleNamespace(columns=[ConsoleResultColumn(name="name", data_type="text")],
                               rows=[["A"], ["B"]] if cursor is None else [["C"], ["D"]],
                               next_cursor="next" if cursor is None else None, truncated=False)

    def close_result(self, owner, workspace, execution, result):
        self.closed.append(result)

    def cancel(self, owner, workspace, execution):
        self.cancelled = True


@pytest.fixture
def setup():
    services = create_services()
    fresh_calls = []
    def catalog(services, owner, connection_id, namespace, fresh=False, expected=None):
        profile = services.connections.get(owner, connection_id)
        fresh_calls.append(fresh)
        return {**deepcopy(CATALOG), "connectionId": connection_id,
                "connectionRevision": profile.revision, "database": profile.database}
    console = Console()
    services = replace(services, model_catalogs=SimpleNamespace(get=catalog), console=console)
    client = TestClient(create_app(services=services), base_url="http://localhost")
    connection = client.post("/api/v1/connections", json={"name": "Warehouse", "host": "localhost", "database": "warehouse", "username": "reader"}).json()
    response = client.post("/api/v1/schemoo/models", json={"name": "People", "connectionId": connection["id"],
                           "namespace": "public", "definition": DEFINITION, "explore": EXPLORE})
    assert response.status_code == 201, response.text
    model = response.json()
    yield client, {"modelId": model["id"], "expectedRevision": 1, "explore": deepcopy(EXPLORE)}, console, fresh_calls
    client.close()


def test_plan_and_bounded_report_release_results(setup):
    client, body, console, fresh = setup
    plan = client.post("/api/v1/schemer/plan", json=body)
    assert plan.status_code == 200, plan.text
    assert "LIMIT 3" in plan.json()["sql"]
    response = client.post("/api/v1/schemer/query", json=body)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["rows"] == [["A"], ["B"], ["C"]]
    assert report["columns"] == [{"name": "name", "dataType": "text"}]
    assert report["rowLimit"] == 3 and report["limitReached"]
    assert report["elapsedMs"] >= 0
    assert console.closed == ["result"]
    assert console.pages == [None, "next"]
    assert fresh[-1] is True
    assert console.target["statements"] == [report["plan"]["sql"]]


@pytest.mark.parametrize("path", ["plan", "query"])
def test_fixed_root_exposure_revision_and_limit(setup, path):
    client, body, _, _ = setup
    url = f"/api/v1/schemer/{path}"
    changed = deepcopy(body)
    changed["explore"]["root"] = "unrelated"
    response = client.post(url, json=changed)
    assert response.status_code == 422 and response.json()["error"]["code"] == "report_root_changed"
    changed = deepcopy(body)
    changed["explore"]["fields"][0]["column"] = "id"
    assert client.post(url, json=changed).status_code == 422
    changed = deepcopy(body)
    changed["explore"]["limit"] = 101
    assert client.post(url, json=changed).status_code == 422
    changed = {**body, "expectedRevision": 99}
    assert client.post(url, json=changed).status_code == 409
    assert client.post(url, json={**body, "sql": "SELECT 1"}).status_code == 422
    client.app.dependency_overrides[get_current_principal] = lambda: Principal(user_id="someone-else", authentication_source="local_prototype")
    assert client.post(url, json=body).status_code == 404


def test_fetch_failure_releases_all_results():
    console = Console()
    def fail(*args):
        raise RuntimeError("fetch failed")
    console.page = fail
    with pytest.raises(RuntimeError, match="fetch failed"):
        _materialize(console, "owner", console.receipt, {}, 3, threading.Event())
    assert console.closed == ["result"]


def test_failed_execution_releases_partial_results():
    console = Console()
    console.receipt.status = "failed"
    console.receipt.results.append(SimpleNamespace(id="second"))
    with pytest.raises(ApiProblem):
        _materialize(console, "owner", console.receipt, {}, 3, threading.Event())
    assert console.closed == ["result", "second"]


def test_cancellation_releases_results():
    console = Console()
    stopped = threading.Event()
    stopped.set()
    with pytest.raises(ApiProblem):
        _materialize(console, "owner", console.receipt, {}, 3, stopped)
    assert console.cancelled and console.closed == ["result"]


@pytest.mark.parametrize("cancel_task", [False, True])
def test_disconnect_and_task_cancellation_wait_for_cleanup(monkeypatch, cancel_task):
    from schemii.schemer import service
    console = Console()
    started, released = threading.Event(), threading.Event()
    def run(*args):
        started.set()
        assert released.wait(2)
    def cancel(*args):
        console.cancelled = True
        released.set()
    console.run = run
    console.cancel = cancel
    model = SimpleNamespace(connection_id="connection", database="warehouse", namespace="public")
    monkeypatch.setattr(service, "report_plan", lambda *args, **kwargs: (model, {"sql": "SELECT name LIMIT 3"}))
    class Request:
        async def receive(self):
            while not started.is_set():
                await asyncio.sleep(0.001)
            if cancel_task:
                await asyncio.Event().wait()
            return {"type": "http.disconnect"}
    async def scenario():
        work = asyncio.create_task(service.query_report(SimpleNamespace(console=console), "owner",
            SimpleNamespace(explore=SimpleNamespace(limit=3)), Request()))
        if cancel_task:
            while not started.is_set():
                await asyncio.sleep(0.001)
            work.cancel()
        with pytest.raises(asyncio.CancelledError if cancel_task else ApiProblem):
            await work
    asyncio.run(scenario())
    assert console.cancelled
    assert console.closed == ["result"]


def test_cancel_during_reservation_releases_admitted_lease(monkeypatch):
    from schemii.schemer import service
    console = Console()
    entered, released = threading.Event(), threading.Event()
    def reserve(*args, **kwargs):
        entered.set()
        assert released.wait(2)
        return console.receipt
    def run(*args):
        pytest.fail("A cancelled reservation must never execute")
    console.reserve_read_target = reserve
    console.run = run
    model = SimpleNamespace(connection_id="connection", database="warehouse", namespace="public")
    monkeypatch.setattr(service, "report_plan", lambda *args, **kwargs: (model, {"sql": "SELECT name LIMIT 3"}))
    async def scenario():
        work = asyncio.create_task(service.query_report(SimpleNamespace(console=console), "owner",
            SimpleNamespace(explore=SimpleNamespace(limit=3)), SimpleNamespace(receive=asyncio.Event().wait)))
        while not entered.is_set():
            await asyncio.sleep(0.001)
        work.cancel()
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await work
    asyncio.run(scenario())
    assert console.cancelled


def test_standalone_stream_and_export_are_unbounded_plans_with_short_lived_results(setup):
    import json
    client, body, console, _ = setup
    response = client.post("/api/v1/schemer/query/stream", json=body)
    events = [json.loads(line) for line in response.text.splitlines()]
    assert response.status_code == 200
    assert events[-2]["rowCount"] == 4
    assert console.target["operation"] is TargetOperation.REPORT_READ
    assert console.target["expected"].product == "schemer"
    assert "LIMIT" not in console.target["statements"][0]
    assert console.closed == ["result"]
    response = client.post("/api/v1/schemer/query/export", json=body)
    assert response.status_code == 200
    assert console.target["operation"] is TargetOperation.REPORT_EXPORT
    assert response.text.splitlines() == ["name", "A", "B", "C", "D"]
    assert console.closed == ["result", "result"]


def test_role_managed_author_can_create_update_plan_and_reopen_dashboard():
    services = create_services()
    profile = services.connections.create_schemii_owned(PostgresConnectionCreate(
        name="Managed warehouse", host="localhost", database="warehouse",
        username="report_reader", password="managed-test-password"))
    def catalog(scoped, owner, connection_id, namespace, fresh=False, expected=None):
        selected = scoped.connections.get(owner, connection_id)
        return {**deepcopy(CATALOG), "connectionId": connection_id, "database": selected.database}
    services = replace(services, model_catalogs=SimpleNamespace(get=catalog))
    app = create_app(services=services)
    auth = AuthService(enabled=True, setup_token="unused-test-token")
    app.state.auth = auth
    services.connections.set_authority(auth)
    with auth.store.transaction(write=True) as state:
        state["users"]["managed-author"] = {
            "id": "managed-author", "username": "managed-author", "display_name": "Managed author",
            "password_hash": password_hash("managed-author-test-password"), "is_admin": False, "disabled": False,
        }
        state["roles"]["managed-report-author"] = {
            "id": "managed-report-author", "name": "Managed report author",
            "capabilities": ["schemoo:access", "schemer:access", "schemer:author"],
            "user_ids": ["managed-author"], "dashboards": [],
            "connections": [{"owner_id": SCHEMII_CONNECTION_OWNER_ID,
                             "connection_id": profile.id, "allow_authoring": True}],
        }

    with TestClient(app, base_url="https://localhost:8001",
                    headers={"Origin": "https://localhost:8001"}) as client:
        assert client.post("/api/v1/auth/login", json={
            "username": "managed-author", "password": "managed-author-test-password",
        }).status_code == 200
        model_response = client.post("/api/v1/schemoo/models", json={
            "name": "Managed people", "connectionId": profile.id, "namespace": "public",
            "definition": DEFINITION,
        })
        assert model_response.status_code == 201, model_response.text
        model = model_response.json()
        report_body = {"modelId": model["id"], "expectedRevision": model["revision"], "explore": EXPLORE}
        assert client.post("/api/v1/schemer/plan", json=report_body).status_code == 200

        dashboard_body = {
            "name": "Managed people report", "modelId": model["id"], "modelRevision": model["revision"],
            "tiles": [{"id": "people", "title": "People", "kind": "detail",
                       "detailFields": [{"table": "people", "column": "name"}], "limit": 20}],
        }
        created = client.post("/api/v1/schemer/dashboards", json=dashboard_body)
        assert created.status_code == 201, created.text
        dashboard = created.json()
        update = {**dashboard_body, "name": "Managed people report updated",
                  "expectedRevision": dashboard["revision"]}
        updated = client.put(f"/api/v1/schemer/dashboards/{dashboard['id']}", json=update)
        assert updated.status_code == 200, updated.text
        dashboard = updated.json()
        assert client.get(f"/api/v1/schemer/dashboards/{dashboard['id']}").status_code == 200
        tile_plan = client.post(
            f"/api/v1/schemer/dashboards/{dashboard['id']}/tiles/people/plan",
            json={"expectedRevision": dashboard["revision"]},
        )
        assert tile_plan.status_code == 200, tile_plan.text
        with auth.store.transaction(write=True) as state:
            state["roles"]["managed-report-author"]["connections"] = []
        assert client.post("/api/v1/schemer/plan", json=report_body).status_code == 404
        denied_create = client.post("/api/v1/schemer/dashboards", json=dashboard_body)
        assert denied_create.status_code == 404
        denied_update_body = {**dashboard_body, "name": "Managed people report updated",
                              "expectedRevision": dashboard["revision"]}
        denied_update = client.put(f"/api/v1/schemer/dashboards/{dashboard['id']}", json=denied_update_body)
        assert denied_update.status_code == 404
        denied_run = client.post(
            f"/api/v1/schemer/dashboards/{dashboard['id']}/tiles/people/plan",
            json={"expectedRevision": dashboard["revision"]},
        )
        assert denied_run.status_code == 404


@pytest.mark.parametrize("path, trigger, status", [
    ("query", "disconnect", 499),
    ("dashboards/d/parameter-values", "disconnect", 499),
    ("query", "shutdown_during_auth", 503),
    ("query/stream", "shutdown_after_headers", 200),
    ("query/export", "shutdown_after_headers", 200),
    ("query/export", "disconnect_after_rows", 200),
    ("query/export", "deadline", 200),
    ("query/export", "completed", 200),
])
def test_mounted_report_disconnect_and_shutdown(setup, monkeypatch, path, trigger, status):
    """Exercise the real receive wrappers, including auth and response forwarding."""
    import json
    from schemii.common.metadata.models import LOCAL_PROTOTYPE_USER_ID
    from schemii.schemer import routes
    from schemii.schemoo import service

    client, body, console, _ = setup
    app = client.app
    gate = app.state.report_admission
    entered, release = threading.Event(), threading.Event()
    before_headers = trigger == "shutdown_during_auth"

    def block(*args, **kwargs):
        entered.set()
        assert release.wait(2)

    def resolve(token):
        assert token == "test"
        if before_headers:
            block()
        return {"id": LOCAL_PROTOTYPE_USER_ID}

    app.state.auth = SimpleNamespace(enabled=True, resolve=resolve, audit=lambda *args: None,
        capabilities=lambda actor: ["schemer:access", "schemer:author"])
    streaming = path in {"query/stream", "query/export"}
    if streaming:
        page = console.page

        def read(*args, **kwargs):
            if args[-1] and trigger != "completed":
                block()
            return page(*args, **kwargs)

        console.page = read
        console.run = lambda *args, **kwargs: None
        if trigger == "deadline":
            monkeypatch.setattr("schemii.schemer.streaming.EXPORT_SECONDS", 0.1)
    else:
        console.run = block

    def cancel(*args):
        console.cancelled = True
        release.set()

    console.cancel = cancel
    if path.endswith("parameter-values"):
        dashboard = SimpleNamespace(model_id=body["modelId"])
        model = SimpleNamespace(connection_id="c", database="d", namespace="n",
            definition=SimpleNamespace(scopes=[SimpleNamespace(id="s", requirement="required")]))
        monkeypatch.setattr(routes, "prepare_dashboard",
                            lambda *args: (dashboard, app.state.services, {"edit": True}))
        monkeypatch.setattr(service, "load_model", lambda *args: model)
        monkeypatch.setattr(service, "model_catalog", lambda *args, **kwargs: {})
        monkeypatch.setattr(service, "domain_query", lambda *args: {"sql": "SELECT 1"})
        body = dict(expectedRevision=1, scopeId="s", alternativeId="a", parameterId="p",
                    consoleId="con_" + "a" * 32)

    async def scenario():
        incoming = asyncio.Queue()
        incoming.put_nowait({"type": "http.request", "body": json.dumps(body).encode()})
        sent = []
        rows_sent = asyncio.Event()

        async def send(message):
            sent.append(message)
            if b"B" in message.get("body", b""):
                rows_sent.set()
            if trigger == "completed" and message["type"] == "http.response.body" and not message.get("more_body"):
                await gate.close()

        scope = dict(type="http", method="POST", scheme="https", path="/api/v1/schemer/" + path,
                     query_string=b"", headers=[(b"host", b"localhost"), (b"origin", b"https://localhost"),
                         (b"cookie", b"schemii_session=test"), (b"content-type", b"application/json")])
        request = asyncio.create_task(app(scope, incoming.get, send))
        try:
            if trigger != "completed":
                while not entered.is_set() and not request.done():
                    await asyncio.sleep(0.001)
                assert entered.is_set(), sent
                if streaming:
                    await rows_sent.wait()
            if trigger.startswith("disconnect"):
                incoming.put_nowait({"type": "http.disconnect"})
            elif trigger.startswith("shutdown"):
                closing = asyncio.create_task(gate.close())
                await asyncio.sleep(0)
                if before_headers:
                    assert not closing.done()
                    release.set()
                await closing
            outcome, = await asyncio.gather(request, return_exceptions=True)
        finally:
            release.set()
        starts = [m for m in sent if m["type"] == "http.response.start"]
        assert [m["status"] for m in starts] == [status]
        frames = [m for m in sent if m["type"] == "http.response.body"]
        terminal = [m for m in frames if not m.get("more_body")]
        if streaming and trigger != "completed":
            assert not terminal, frames
            if path == "query/export":
                assert b"".join(m["body"] for m in frames).splitlines() == [b"name", b"A", b"B"]
            else:
                assert json.loads(frames[-1]["body"])["type"] == "rows"
            if trigger == "shutdown_after_headers":
                assert isinstance(outcome, asyncio.CancelledError)
            elif trigger == "deadline":
                assert isinstance(outcome, TimeoutError)
            else:
                assert outcome is None
        else:
            assert outcome is None and len(terminal) == 1
        if before_headers:
            assert dict(starts[0]["headers"])[b"retry-after"] == b"1"
            error = json.loads(b"".join(m.get("body", b"") for m in sent))["error"]
            assert error["retryable"] and error["code"] == "report_capacity_exceeded"
            assert not hasattr(console, "target")
        elif trigger == "completed":
            assert b"".join(m["body"] for m in frames).splitlines() == [b"name", b"A", b"B", b"C", b"D"]
            assert not console.cancelled and console.closed == ["result"]
        else:
            assert console.cancelled and console.closed == ["result"]
        assert gate.interactive.value == 4 and gate.exports.value == 2
        assert gate.workers.borrowed_tokens == gate.cleanup.borrowed_tokens == 0

    asyncio.run(asyncio.wait_for(scenario(), 1))
