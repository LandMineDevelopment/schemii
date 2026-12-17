"""Assistant report edits and samples must keep all original contributors."""

from contextlib import nullcontext
from types import SimpleNamespace as NS

import pytest

import test_ai_approval_sources as approvals
import test_ai_inventory_conversations as inventory
from schemii.common.ai.pi import PiReply
from schemii.common.connections.operations import TargetChangedError
from schemii.common.query_executions.cancellation import check_query_authority
from schemii.schemer import ai_tools
from schemii.schemer.dashboard_models import DashboardCreate
from schemii.schemer.dashboard_store import PostgresDashboardRepository
from schemii.schemii.console.repository import InMemoryConsoleRepository
from schemii.schemii.console.service import ConsoleService
from test_console import ConsolePostgresGateway

report = inventory.report
viewer = inventory.viewer
call = inventory.dashboard_call


def _edit(dashboard, **updates):
    body = dashboard.model_dump(
        mode="json",
        by_alias=True,
        exclude={"id", "owner_id", "revision", "created_at", "updated_at"},
    )
    return dict(body, expectedRevision=dashboard.revision, **updates)


def _author(report, action=None):
    case = approvals._author(
        report,
        [call("list_dashboards"), action, PiReply("Done", ())],
    )
    case.other = report.services.dashboards.create(
        "author",
        DashboardCreate(name="Independent", model_id=report.model.id, model_revision=1),
    )
    return case


def _change(case, monkeypatch, change):
    report = case.report
    services = report.services
    if change == "author":
        report.request.app.state.auth.capabilities = lambda actor: ["schemer:access"]
    elif change == "account":
        report.state["actor"] = "someone-else"
    elif change == "profile":
        get = services.connections.get

        def revised(*args):
            return get(*args).model_copy(update={"revision": 2})

        monkeypatch.setattr(services.connections, "get", revised)
    elif change == "model":
        services.models.update(
            "author",
            report.model.id,
            dict(expectedRevision=1, name="Edited", definition={}),
        )
    elif change == "secondary":
        services.dashboards.update(
            "author", case.other.id, _edit(case.other, name="Revised")
        )
    elif change == "selected":
        case.grants.pop(0)
    elif change == "grant":
        case.grants.pop()
    elif change == "role":
        case.grants[-1]["role_id"] = "substitute"
    else:
        assert change == "none"


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    "change", ["author", "profile", "model", "secondary", "account", "none"]
)
def test_dashboard_update_rechecks_after_lock(report, restart, change, monkeypatch):
    original = report.dashboard
    case = _author(report, call("update_dashboard", _edit(original, name="Updated")))
    waiting = approvals._send_author(case)
    assert waiting["status"] == "waiting_approval"
    assert case.other.id in str(case.runtime.requests[-1])
    if restart:
        approvals._restart(case)
    from schemii.schemer import dashboard_store

    update = dashboard_store._update
    observed = []

    def after_wait(current, request):
        if current.id == original.id:
            observed.append(current.revision)
            _change(case, monkeypatch, change)
        return update(current, request)

    monkeypatch.setattr(dashboard_store, "_update", after_wait)
    saved = inventory.decide(case, True, "author", report.request)
    assert observed == [1]
    current = report.services.dashboards.get("author", original.id)
    if change == "none":
        assert current.name == "Updated" and current.revision == 2
        assert saved["status"] == "idle" and len(case.runtime.requests) == 3
    else:
        assert current == original
        assert saved["status"] == "failed" and len(case.runtime.requests) == 2
        assert saved["activity"][-1]["status"] == "failed"


def _query(
    case, monkeypatch, operation="execute_tile", *, actor="viewer", restart=True
):
    report = case.report
    services = report.services
    gateway = ConsolePostgresGateway()
    repository = InMemoryConsoleRepository()
    console = services.console = ConsoleService(
        repository=repository,
        connection_access=services.connections.for_product("schemii"),
        postgres=gateway,
        workspaces=None,
    )
    scope = ai_tools.authorize(services, actor, report.dashboard.id, report.request)
    model = scope.services.models.get(actor, report.dashboard.model_id)
    plan = {"sql": "SELECT 7", "outputLabels": ["Count"]}
    monkeypatch.setattr(ai_tools, "tile_plan", lambda *a, **kw: (model, plan))
    peer = scope.services.console.reserve_read_target(
        actor,
        connection_id=model.connection_id,
        database=model.database,
        namespace=model.namespace,
        console_id="con_" + "a" * 32,
        statements=["SELECT 1"],
        protect_result=True,
    )
    scope.services.console.run(actor, peer.id)
    (case.peer,) = console.get_owned(actor, peer.id).results
    gateway.executed.clear()
    args = {"tileId": "tile-1"}
    if operation == "parameter_values":
        args = dict(
            scopeId="region", alternativeId="region_one", parameterId="region_value"
        )
        monkeypatch.setattr(ai_tools, "domain_query", lambda *a, **kw: plan)
    elif operation == "drill_tile":
        args["selection"] = dict(dimensions=[], measureIndex=0)
    case.runtime.replies = [
        call("list_dashboards"),
        call(operation, args),
        PiReply("Done", ()),
    ]
    case.service.store.update(
        actor,
        case.chat["id"],
        lambda chat: chat["modes"].update({operation: "ask"}),
    )
    case.chat["revision"] += 1
    waiting = case.run() if actor == "viewer" else approvals._send_author(case)
    assert waiting["status"] == "waiting_approval"
    assert case.other.id in str(case.runtime.requests[-1])
    if restart:
        approvals._restart(case)
    return console, repository, gateway


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("change", ["grant", "role", "secondary", "selected", "none"])
def test_viewer_rechecks_after_claim(viewer, monkeypatch, restart, change):
    console, repository, gateway = _query(viewer, monkeypatch, restart=restart)
    claim = repository.claim
    actors = []

    def after_claim(*args):
        record = claim(*args)
        actors.append(record.owner_id)
        _change(viewer, monkeypatch, change)
        return record

    monkeypatch.setattr(repository, "claim", after_claim)
    try:
        saved = inventory.decide(viewer, True, "viewer", viewer.report.request)
        assert actors == ["viewer"]
        assert len(gateway.executed) == int(change == "none")
        assert list(console._transient_results) == [viewer.peer.id]
        assert saved["status"] == ("idle" if change == "none" else "failed")
        assert len(viewer.runtime.requests) == (3 if change == "none" else 2)
    finally:
        console.close()


@pytest.mark.parametrize(
    "boundary",
    ["reserve", "publish_backend", "statement", "succeed", "get_owned", "page"],
)
@pytest.mark.parametrize("actor", ["author", "viewer"])
def test_report_query_waits(report, viewer, monkeypatch, boundary, actor):
    case = _author(report) if actor == "author" else viewer
    console, repository, gateway = _query(case, monkeypatch, actor=actor)
    changed = []

    def change():
        changed.append(True)
        _change(case, monkeypatch, "secondary" if actor == "author" else "grant")

    if boundary == "statement":

        def before_sql(connection, namespace, statements, *, on_started):
            assert on_started(123)
            change()
            check_query_authority()
            gateway.executed.append(statements)
            return ()

        monkeypatch.setattr(gateway, "execute_console", before_sql)
    else:
        target = console if boundary in {"get_owned", "page"} else repository
        original = getattr(target, boundary)

        def after(*args, **kwargs):
            result = original(*args, **kwargs)
            change()
            return result

        monkeypatch.setattr(target, boundary, after)
    try:
        saved = inventory.decide(case, True, actor, report.request)
        assert changed == [True]
        assert len(gateway.executed) == int(
            boundary in {"succeed", "get_owned", "page"}
        )
        assert list(console._transient_results) == [case.peer.id]
        assert saved["status"] == "failed" and len(case.runtime.requests) == 2
        assert saved["activity"][-1]["status"] == "failed"
    finally:
        console.close()


@pytest.mark.parametrize("operation", ["drill_tile", "parameter_values"])
@pytest.mark.parametrize("revoke", [False, True])
def test_viewer_lookups_and_drills_keep_the_same_role(
    viewer, monkeypatch, operation, revoke
):
    viewer.grants[0]["can_drill"] = True
    viewer.report.state["viewer_author"] = True
    console, repository, gateway = _query(viewer, monkeypatch, operation)
    claim = repository.claim
    calls = []

    def after_claim(*args):
        record = claim(*args)
        calls.append((record.owner_id, record.target.connection_id))
        if revoke:
            viewer.grants[-1]["role_id"] = "replacement"
        return record

    monkeypatch.setattr(repository, "claim", after_claim)
    try:
        saved = inventory.decide(viewer, True, "viewer", viewer.report.request)
        assert calls == [("viewer", viewer.grants[0]["connection_id"])]
        assert len(gateway.executed) == int(not revoke)
        assert saved["status"] == ("failed" if revoke else "idle")
        assert list(console._transient_results) == [viewer.peer.id]
    finally:
        console.close()


def test_author_does_not_recheck_undisclosed_dashboard_or_affect_human_access(
    report, monkeypatch
):
    case = _author(
        report, call("update_dashboard", _edit(report.dashboard, name="Edited"))
    )
    case.runtime.replies.pop(0)
    approvals._send_author(case)
    assert case.other.id not in str(case.runtime.requests)
    _change(case, monkeypatch, "secondary")
    approvals._restart(case)
    saved = inventory.decide(case, True, "author", report.request)
    assert saved["status"] == "idle"
    services = report.services
    current = services.dashboards.get("author", report.dashboard.id)
    assert current.revision == 2
    human = ai_tools.authorize(services, "author", current.id, report.request)
    assert human.access.check_contributors is None
    assert (
        services.dashboards.update(
            "author", current.id, _edit(current, name="Human")
        ).revision
        == 3
    )


def test_two_approved_edits_advance_only_the_confirmed_revision(report):
    first = call("update_dashboard", _edit(report.dashboard, name="First"))
    first.tool_calls[0][1]["actions"].append(
        {
            "operation": "update_dashboard",
            "args": dict(_edit(report.dashboard, name="Second"), expectedRevision=2),
        }
    )
    case = _author(report, first)
    approvals._send_author(case)
    approvals._restart(case)
    saved = inventory.decide(case, True, "author", report.request)
    current = report.services.dashboards.get("author", report.dashboard.id)
    assert (current.name, current.revision) == ("Second", 3)
    assert saved["status"] == "idle"
    assert [r["status"] for r in saved["activity"]] == ["succeeded"] * 3


@pytest.mark.parametrize("changed", [True, False])
def test_nonselected_viewer_profile_pinned_after_claim(viewer, monkeypatch, changed):
    connections = viewer.report.services.connections
    get = connections.get
    grant = viewer.grants[-1]
    source = get(grant["connection_owner_id"], grant["connection_id"]).model_copy(
        update={"id": "pg_" + "e" * 32}
    )
    grant["connection_id"] = source.id

    def resolve(owner, key):
        if key == source.id:
            assert owner == source.owner_id
            return source
        return get(owner, key)

    monkeypatch.setattr(connections, "get", resolve)
    console, repository, gateway = _query(viewer, monkeypatch)
    claim = repository.claim

    def after_claim(*args):
        nonlocal source
        record = claim(*args)
        if changed:
            source = source.model_copy(update={"revision": 2})
        return record

    monkeypatch.setattr(repository, "claim", after_claim)
    try:
        saved = inventory.decide(viewer, True, "viewer", viewer.report.request)
        assert len(gateway.executed) == int(not changed)
        assert list(console._transient_results) == [viewer.peer.id]
        assert saved["status"] == ("failed" if changed else "idle")
    finally:
        console.close()


@pytest.mark.parametrize("changed", [True, False])
def test_locked_decision_uses_only_the_dashboard_writer_cursor(
    report, changed, monkeypatch
):
    case = _author(report)
    services = report.services
    selected = report.dashboard
    scope = ai_tools.authorize(services, "author", selected.id, report.request)
    expected = ai_tools.inventory_evidence(
        services, "author", report.request, [selected.id, case.other.id]
    )
    guard = ai_tools.action_guard(scope, expected)
    profile = services.connections.get(
        "author", report.model.connection_id
    ).model_dump()
    profile["database_name"] = profile.pop("database")
    calls = []

    class Cursor:
        def execute(self, sql, params):
            if "FOR UPDATE" in sql:
                calls.append("lock")
                assert params == ("author", selected.id)
                self.row = selected.model_dump()
            elif "UPDATE schemer.dashboards" in sql:
                calls.append("write")
                self.row = dict(selected.model_dump(), revision=2, name="Edited")
            else:
                calls.append("decision")
                assert "FOR SHARE" not in sql and "FOR KEY" not in sql
                assert params["actor"] == "author" and set(params["ids"]) == set(
                    expected
                )
                assert params["connections"] == [report.model.connection_id]
                self.row = dict(
                    roles=[
                        dict(
                            id="author-role",
                            capabilities=["schemer:access", "schemer:author"],
                            dashboards=[],
                            connections=[],
                        )
                    ],
                    resources=[
                        dict(
                            id=key,
                            revision=2 if changed and key == case.other.id else 1,
                            model_id=report.model.id,
                            model_revision=1,
                            database="sales",
                            profile=profile,
                            source=profile,
                        )
                        for key in expected
                    ],
                )

        def fetchone(self):
            return self.row

    def checkout():
        assert not calls, "Nested metadata checkout"
        calls.append("checkout")
        return nullcontext(NS(cursor=lambda: nullcontext(Cursor())))

    monkeypatch.setattr(services, "dashboards", PostgresDashboardRepository(checkout))
    with pytest.raises(TargetChangedError) if changed else nullcontext():
        services.dashboards.update(
            "author", selected.id, _edit(selected, name="Edited"), check_sources=guard
        )
    assert calls == ["checkout", "lock", "decision"] + ([] if changed else ["write"])
