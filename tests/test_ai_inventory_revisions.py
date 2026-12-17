"""All resources disclosed in a temporary answer must still match at delivery."""

from types import SimpleNamespace as NS

import pytest

import test_ai_inventory_conversations as inventory
from schemii.common.ai.pi import PiReply
from schemii.common.postgres.models import PostgresNamespace
from schemii.schemer import ai_tools as reports
from schemii.schemer.dashboard_models import DashboardCreate
from schemii.schemoo import ai_tools as models
from test_schemoo_ai_conversations import call

model_chat = inventory.model_chat
library = inventory.library
report = inventory.report
viewer = inventory.viewer

ANSWER = "Current private metadata"
NAMESPACE = "restricted_schema"


def _managed_chat(case, **modes):
    service = case.service
    service.cancel("alice", case.chat["id"])
    case.chat = service.create(
        "alice",
        dict(
            providerId="openai",
            aiModelId="test-model",
            modelId=case.other.id,
            modes=dict(list_connections="disabled", list_models="disabled", **modes),
        ),
    )
    queued = service.send(
        "alice",
        case.chat["id"],
        dict(expectedRevision=case.chat["revision"], text="Describe this model"),
    )
    case.run = lambda: service.run("alice", case.chat["id"], queued["turnId"])


def _live(case, operation, monkeypatch):
    args = dict(connectionId=case.source.id)
    if operation == "catalog":
        args["namespace"] = "public"
        monkeypatch.setattr(
            models.routes,
            "inspect_model_source",
            lambda *a, **kw: {"tables": [{"name": NAMESPACE}]},
        )
    else:
        case.services.postgres = NS(
            list_namespaces=lambda *_: [PostgresNamespace(name=NAMESPACE, system=False)]
        )
    return call(dict(operation=operation, args=args))


@pytest.mark.parametrize("operation", ["list_namespaces", "catalog"])
@pytest.mark.parametrize("review", ["automatic", "ask", "later", "evicted"])
def test_selected_live_metadata_uses_temporary_history(
    library, monkeypatch, operation, review
):
    case = library
    mode = "ask" if review in {"ask", "evicted"} else "automatic"
    _managed_chat(case, update_explore="ask", **{operation: mode})
    update = case.runtime.replies[0]
    case.runtime.replies = [_live(case, operation, monkeypatch)]
    if review == "later":
        case.runtime.replies.append(update)
    case.runtime.replies.append(PiReply(ANSWER, ()))
    case.run()
    if review == "evicted":
        case.service.continuations.clear()
    if review != "automatic":
        inventory.decide(case, True)
    saved = case.service.store.get("alice", case.chat["id"])
    assert saved["status"] == "idle"
    assert all(r["status"] == "succeeded" for r in saved["activity"])
    if review != "evicted" or operation == "list_namespaces":
        assert NAMESPACE in str(case.runtime.requests[-1])
    assert ANSWER in str(case.service.snapshot("alice", case.chat["id"]))
    assert ANSWER not in str(saved)
    case.runtime.replies.append(PiReply("Next answer", ()))
    queued = case.service.send(
        "alice",
        case.chat["id"],
        dict(expectedRevision=saved["revision"], text="Continue"),
    )
    case.service.run("alice", case.chat["id"], queued["turnId"])
    assert ANSWER not in str(case.runtime.requests[-1])
    assert NAMESPACE not in str(case.runtime.requests[-1])
    case.change("grant")
    retained = case.service.snapshot("alice", case.chat["id"])
    assert ANSWER not in str(retained) and "Next answer" in str(retained)


def test_selected_saved_model_alone_is_durable(library):
    case = library
    _managed_chat(case)
    case.runtime.replies = [call("get_model"), PiReply("Saved answer", ())]
    case.run()
    assert "Saved answer" in str(case.service.store.get("alice", case.chat["id"]))


def _wait_for_picker(case, change, monkeypatch):
    repo = case.services.connections._repository
    picker = repo.list_for_picker
    calls = []

    def after_read(*args):
        rows = picker(*args)
        if not calls:
            calls.append(True)
            if change == "definition":
                case.services.models.update(
                    "alice",
                    case.other.id,
                    dict(expectedRevision=1, name="Edited", definition={}),
                )
            elif change == "layout":
                case.services.models.update_layout(
                    "alice", case.other.id, dict(expectedRevision=1, layout={})
                )
            elif change == "selected":
                case.services.models.update_explore(
                    "alice",
                    case.model.id,
                    {"expectedRevision": 1, "explore": {"limit": 10}},
                )
            else:
                case.change(change)
        return rows

    monkeypatch.setattr(repo, "list_for_picker", after_read)
    return calls


@pytest.mark.parametrize(
    "change", ["profile", "model", "definition", "layout", "selected", "grant", "none"]
)
@pytest.mark.parametrize("delivery", ["provider", "snapshot", "stream"])
def test_picker_wait_requires_one_current_decision(
    library, monkeypatch, change, delivery
):
    case = library
    sent, calls = [], []

    def deliver(*args, **kwargs):
        if delivery == "provider":
            calls.append(_wait_for_picker(case, change, monkeypatch))
            if kwargs["is_authorized"]():
                sent.append(kwargs["messages"])
        if delivery == "stream":
            kwargs["on_text"](ANSWER)
            calls.append(_wait_for_picker(case, change, monkeypatch))
            if case.service.snapshot("alice", case.chat["id"])["stream"]:
                sent.append(ANSWER)
        return PiReply(ANSWER, ())

    case.runtime.replies = [deliver]
    case.run()
    if delivery == "snapshot":
        assert ANSWER in str(case.service.snapshot("alice", case.chat["id"]))
        calls.append(_wait_for_picker(case, change, monkeypatch))
        if ANSWER in str(case.service.snapshot("alice", case.chat["id"])):
            sent.append(ANSWER)
    assert calls == [[True]]
    assert bool(sent) == (change == "none")


def _report_wait(case, change, monkeypatch):
    authorize = reports.authorize
    connections = case.report.services.connections
    get = connections.get
    checked = []

    def after_read(*args):
        result = authorize(*args)
        if result.dashboard.id == case.report.dashboard.id:
            return result
        checked.append(result.dashboard)
        if len(checked) == 2:
            first = checked[0] if change != "selected" else case.report.dashboard
            if change == "model":
                case.report.services.models.update(
                    "author",
                    first.model_id,
                    dict(expectedRevision=1, name="Updated", definition={}),
                )
            elif change in {"dashboard", "selected"}:
                case.report.services.dashboards.update(
                    "author",
                    first.id,
                    dict(
                        name="New title",
                        expected_revision=1,
                        model_id=first.model_id,
                        model_revision=1,
                    ),
                )
            elif change in {"effective", "source"}:
                key = (
                    case.report.model.connection_id
                    if change == "source"
                    else case.grants[0]["connection_id"]
                )

                def profile(owner, profile_id):
                    current = get(owner, profile_id)
                    return (
                        current.model_copy(update={"revision": 2})
                        if key == profile_id
                        else current
                    )

                monkeypatch.setattr(connections, "get", profile)
            elif change == "grant":
                case.grants[:] = [
                    g for g in case.grants if g["dashboard_id"] != first.id
                ]
        return result

    monkeypatch.setattr(reports, "authorize", after_read)
    return checked


@pytest.mark.parametrize(
    "change", ["dashboard", "model", "effective", "source", "selected", "grant", "none"]
)
@pytest.mark.parametrize("delivery", ["provider", "snapshot", "stream"])
def test_viewer_wait_rechecks_disclosed_revisions(
    viewer, monkeypatch, change, delivery
):
    case = viewer
    third = case.report.services.dashboards.create(
        "author",
        DashboardCreate(name="Third", model_id=case.report.model.id, model_revision=1),
    )
    case.grants.append(
        dict(case.grants[-1], dashboard_id=third.id, role_id="third-role")
    )
    sent, checks = [], []

    def snapshot():
        return case.service.snapshot("viewer", case.chat["id"], case.report.request)

    def deliver(*args, **kwargs):
        if delivery == "provider":
            checks.append(_report_wait(case, change, monkeypatch))
            if kwargs["is_authorized"]():
                sent.append(kwargs["messages"])
        if delivery == "stream":
            kwargs["on_text"](ANSWER)
            checks.append(_report_wait(case, change, monkeypatch))
            if snapshot()["stream"]:
                sent.append(ANSWER)
        return PiReply(ANSWER, ())

    case.runtime.replies[-1] = deliver
    case.run()
    if delivery == "snapshot":
        assert ANSWER in str(snapshot())
        checks.append(_report_wait(case, change, monkeypatch))
        if ANSWER in str(snapshot()):
            sent.append(ANSWER)
    assert len(checks[0]) >= 2
    assert bool(sent) == (change == "none")


@pytest.mark.parametrize(
    "selection", ["selected", "direct", "list_models", "list_connections"]
)
@pytest.mark.parametrize("change", ["profile", "model", "none"])
def test_resumed_disclosures_with_implicit_lists_off(
    library, monkeypatch, selection, change
):
    case = library
    if selection == "selected":
        _managed_chat(case, list_namespaces="ask")
        reply = _live(case, "list_namespaces", monkeypatch)
    else:
        operation = "get_model" if selection == "direct" else selection
        modes = dict(list_models="disabled", list_connections="disabled")
        modes[operation] = "ask"
        case.service.store.update(
            "alice", case.chat["id"], lambda v: v["modes"].update(modes)
        )
        reply = call(
            dict(
                operation=operation,
                args={"modelId": case.other.id} if selection == "direct" else {},
            )
        )
    sent, checked = [], []

    def deliver(*args, **kwargs):
        checked.append(_wait_for_picker(case, change, monkeypatch))
        if kwargs["is_authorized"]():
            sent.append(kwargs["messages"])
        return PiReply(ANSWER, ())

    case.runtime.replies = [reply, deliver]
    case.run()
    saved = inventory.decide(case, True)
    assert checked == [[True]]
    assert [r["status"] for r in saved["activity"]] == ["succeeded"]
    # A connection list did not disclose this other model.
    valid = change == "none" or (selection == "list_connections" and change == "model")
    assert bool(sent) == valid
    assert saved["status"] == ("idle" if valid else "failed")


@pytest.mark.parametrize("change", ["dashboard", "effective", "none"])
def test_resumed_viewer_checks_each_profile_even_on_same_database(
    viewer, monkeypatch, change
):
    case = viewer
    connections = case.report.services.connections
    get = connections.get
    original = get(
        case.grants[0]["connection_owner_id"], case.grants[0]["connection_id"]
    )
    peer = original.model_copy(update={"id": "pg_" + "e" * 32})
    case.grants[-1]["connection_id"] = peer.id

    def profile(owner, key):
        return peer if key == peer.id else get(owner, key)

    monkeypatch.setattr(connections, "get", profile)
    third = case.report.services.dashboards.create(
        "author",
        DashboardCreate(name="Third", model_id=case.report.model.id, model_revision=1),
    )
    case.grants.append(
        dict(case.grants[0], dashboard_id=third.id, role_id="third-role")
    )
    case.service.store.update(
        "viewer", case.chat["id"], lambda v: v["modes"].update(get_dashboard="ask")
    )
    case.chat["revision"] += 1
    sent, checks = [], []
    authorize = reports.authorize

    def after_lookup(*args):
        nonlocal peer
        result = authorize(*args)
        checks.append(result.dashboard.id)
        if result.dashboard.id == third.id:
            if change == "effective":
                peer = peer.model_copy(update={"revision": 2})
            elif change == "dashboard":
                case.report.services.dashboards.update(
                    "author",
                    case.other.id,
                    dict(
                        name="Edited",
                        expected_revision=1,
                        model_id=case.other.model_id,
                        model_revision=1,
                    ),
                )
        return result

    def send(*args, **kwargs):
        monkeypatch.setattr(reports, "authorize", after_lookup)
        if kwargs["is_authorized"]():
            sent.append(kwargs["messages"])
        return PiReply(ANSWER, ())

    case.runtime.replies = [
        inventory.dashboard_call("list_dashboards"),
        inventory.dashboard_call("get_dashboard"),
        send,
    ]
    case.run()
    saved = inventory.decide(case, True, "viewer", case.report.request)
    assert checks.index(case.other.id) < checks.index(third.id)
    assert bool(sent) == (change == "none")
    assert [r["status"] for r in saved["activity"]] == ["succeeded", "succeeded"]
