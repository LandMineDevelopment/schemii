"""Disclosure authority follows a review across eviction and process restarts."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

import test_ai_inventory_conversations as inventory
import test_ai_secondary_conversations as secondary
import test_schemer_ai
from schemii.common.ai.conversations import Conversations
from schemii.common.ai.pi import PiReply
from schemii.common.api.errors import ApiProblem
from schemii.schemer import ai_tools as reports
from test_schemoo_ai_conversations import FakeRuntime, call

model_chat = inventory.model_chat
library = inventory.library
report = inventory.report
viewer = inventory.viewer


def _restart(case):
    previous = case.service
    case.service = Conversations(
        previous.store,
        previous.runtime,
        previous.services,
        previous.adapter,
        auth=previous.auth,
    )


def _propose(case, *, implicit=False):
    if not implicit:
        secondary._disable_lists(case)
    preview = call(
        dict(
            operation="create_preview",
            args=dict(name=case.other.name, explore={"limit": 3}),
        )
    )
    case.runtime.replies = [preview, PiReply(case.other.name, ())]
    if not implicit:
        case.runtime.replies.insert(0, secondary._read(case.other))
    case.run()
    pending = case.service.snapshot("alice", case.chat["id"])["pending"]
    assert case.other.name in str(pending["actions"])
    assert "targetDigests" not in pending and "sourceProof" not in pending
    return pending


@pytest.mark.parametrize("implicit", [False, True])
@pytest.mark.parametrize("change", ["grant", "profile", "model", "none"])
@pytest.mark.parametrize("restart", [False, True])
def test_preview_rechecks_initial_and_direct_sources(
    library, restart, change, implicit
):
    case = library
    _propose(case, implicit=implicit)
    if restart:
        _restart(case)
    else:
        case.service.continuations.clear()
    case.change(change)
    snapshot = case.service.snapshot("alice", case.chat["id"])
    requests = len(case.runtime.requests)
    saved = inventory.decide(case, True)
    previews = case.services.models.list_previews("alice", case.model.id)
    if change == "none":
        assert case.other.name in str(snapshot["pending"])
        assert [p.name for p in previews] == [case.other.name]
        assert saved["status"] == "idle"
        assert saved["messages"][-1].get("transient")
        assert case.other.name not in str(saved)
        assert "sourceProof" not in str(case.runtime.requests)
        case.change("grant")
        assert case.other.name not in str(
            case.service.snapshot("alice", case.chat["id"])
        )
    else:
        assert not previews
        assert case.other.name not in str(snapshot)
        assert len(case.runtime.requests) == requests and saved["status"] == "failed"
    assert not case.service.continuations and not case.service.active


def test_pending_disclosure_checks_direct_sources_with_cache(library):
    case = library
    _propose(case)
    case.change("grant")
    assert case.other.name not in str(case.service.snapshot("alice", case.chat["id"]))
    assert case.other.name not in str(case.service.cancel("alice", case.chat["id"]))


@pytest.mark.parametrize("changed", [False, True])
def test_viewer_decision_survives_restart(viewer, changed):
    case = viewer
    scope = case.report.request
    case.service.store.update(
        "viewer",
        case.chat["id"],
        lambda chat: chat["modes"].update(get_dashboard="ask"),
    )
    case.chat["revision"] += 1
    case.runtime.replies[1:] = [
        inventory.dashboard_call("get_dashboard"),
        PiReply(case.other.name, ()),
    ]
    case.run()
    assert case.other.name in str(case.runtime.requests[-1])
    _restart(case)
    if changed:
        case.grants.pop()
    snapshot = case.service.snapshot("viewer", case.chat["id"], scope)
    saved = inventory.decide(case, True, "viewer", scope)
    assert bool(snapshot["pending"]["actions"]) is not changed
    assert len(case.runtime.requests) == (2 if changed else 3)
    assert saved["status"] == ("failed" if changed else "idle")
    assert case.other.name not in str(saved)
    assert len(saved["activity"]) == (1 if changed else 2)


def _author(report, replies):
    report.state["actor"] = "author"
    report.services.metadata = NS(limit_events=Mock())
    service, chat = test_schemer_ai._chat(report, "author")
    service.runtime = FakeRuntime(replies)
    return NS(service=service, runtime=service.runtime, chat=chat, report=report)


def _send_author(case):
    chat = case.service.store.get("author", case.chat["id"])
    queued = case.service.send(
        "author",
        chat["id"],
        dict(expectedRevision=chat["revision"], text="Describe fields"),
        case.report.request,
    )
    case.service.run("author", chat["id"], queued["turnId"])
    return case.service.store.get("author", chat["id"])


@pytest.mark.parametrize("empty", [False, True])
def test_author_live_fields_are_transient_even_without_rows(report, monkeypatch, empty):
    column = "fresh_column_only"
    live = report.services.postgres.introspect()
    columns = live.tables[0].columns
    columns[:] = [] if empty else [columns[0].model_copy(update={"name": column})]
    answer = "No live fields here" if empty else column
    case = _author(
        report,
        [
            inventory.dashboard_call("get_dashboard"),
            PiReply(answer, ()),
            PiReply("Next", ()),
        ],
    )
    saved = _send_author(case)
    assert "modelFields" in str(case.runtime.requests[-1])
    if not empty:
        assert column in str(case.runtime.requests[-1])
    assert answer in str(case.service.snapshot("author", saved["id"], report.request))
    assert answer not in str(saved)
    columns.clear()
    connections = report.services.connections
    get = connections.get
    monkeypatch.setattr(
        connections, "get", lambda *args: get(*args).model_copy(update={"revision": 2})
    )
    assert answer not in str(
        case.service.snapshot("author", saved["id"], report.request)
    )
    _send_author(case)
    assert answer not in str(case.runtime.requests[-1])


def test_saved_dashboard_summary_stays_durable(report):
    case = _author(report, [PiReply("Saved dashboard", ())])
    assert _send_author(case)["messages"][-1]["text"] == "Saved dashboard"


@pytest.mark.parametrize("mode", ["cancel", "preferences", "send", "approval"])
def test_historical_activity_uses_its_own_sources_on_every_response(
    viewer, monkeypatch, mode
):
    case = viewer
    key, scope = case.chat["id"], case.report.request
    plan = inventory.dashboard_call("plan_tile", {"tileId": case.other.name})
    case.runtime.replies[1:] = [plan, PiReply("Finished", ()), PiReply("Next", ())]
    monkeypatch.setattr(reports, "_plan_tile", lambda *args: (None, {}))
    case.run()
    saved = inventory.decide(case, True, "viewer", scope)
    assert saved["activity"][-1]["status"] == "succeeded"
    _restart(case)
    before = case.service.snapshot("viewer", key, scope)
    assert case.other.name in str(before["activity"]) and "sourceProof" not in str(
        before
    )
    if mode == "approval":
        case.runtime.replies.insert(
            0, inventory.dashboard_call("plan_tile", {"tileId": "tile"})
        )
        queued = case.service.send(
            "viewer", key, dict(text="Again", expectedRevision=saved["revision"]), scope
        )
        case.service.run("viewer", key, queued["turnId"])
        saved = case.service.store.get("viewer", key)
    case.grants.pop()
    after = case.service.snapshot("viewer", key, scope)
    assert after["activity"][-1]["status"] == "succeeded"
    assert case.other.name not in str(after)
    body = dict(expectedRevision=saved["revision"])
    if mode == "cancel":
        response = case.service.cancel("viewer", key, scope)
    elif mode == "preferences":
        response = case.service.preferences(
            "viewer", key, dict(body, providerId="provider", aiModelId="model"), scope
        )
    elif mode == "send":
        response = case.service.send("viewer", key, dict(body, text="Next"), scope)
        case.service.run("viewer", key, response["turnId"])
        assert case.other.name not in str(case.runtime.requests[-1])
    else:
        response, actions, rejected = case.service.approval(
            "viewer",
            key,
            dict(body, pendingId=saved["pending"]["id"], approved=True),
            scope,
        )
        case.service.run("viewer", key, response["turnId"], actions, rejected)
        assert case.service.store.get("viewer", key)["status"] == "failed"
    assert case.other.name not in str(response) and "sourceProof" not in str(response)


@pytest.mark.parametrize("legacy", ["missing", "malformed", "target_only"])
def test_unverifiable_proposal_cannot_be_reused_but_can_be_dismissed(library, legacy):
    case = library
    pending = _propose(case)
    key = case.chat["id"]

    def old(value):
        review = value["pending"]
        review.pop("sourceProof", None)
        if legacy == "missing":
            review.pop("targetDigests")
        elif legacy == "malformed":
            review["sourceProof"] = {"keys": [], "temporary": False}

    saved = case.service.store.update("alice", key, old)
    _restart(case)
    assert case.other.name not in str(case.service.snapshot("alice", key))
    body = dict(expectedRevision=saved["revision"], pendingId=pending["id"])
    with pytest.raises(ApiProblem) as error:
        case.service.approval("alice", key, dict(body, approved=True))
    assert error.value.status_code == 409
    value = inventory.decide(case, False)
    assert not value["pending"] and len(case.runtime.requests) == 2
    assert case.services.models.list_previews("alice", case.model.id) == []


@pytest.mark.parametrize("stage", ["pending", "dispatch"])
def test_waiting_for_action_binding_cannot_hide_loss_of_an_earlier_grant(
    library, monkeypatch, stage
):
    case = library
    pending = _propose(case)
    _restart(case)
    service, key = case.service, case.chat["id"]
    if stage == "dispatch":
        saved = service.store.get("alice", key)
        turn, actions, rejected = service.approval(
            "alice",
            key,
            dict(
                approved=True,
                expectedRevision=saved["revision"],
                pendingId=pending["id"],
            ),
        )
    original = service._binding
    calls = []

    def waiting(owner, chat, scoped, action=None):
        result = original(owner, chat, scoped, action)
        if action:
            calls.append(action["operation"])
            case.change("grant")
        return result

    monkeypatch.setattr(service, "_binding", waiting)
    if stage == "pending":
        assert case.other.name not in str(service.snapshot("alice", key))
    else:
        service.run("alice", key, turn["turnId"], actions, rejected)
        assert service.store.get("alice", key)["status"] == "failed"
    assert calls == ["create_preview"]
    assert case.services.models.list_previews("alice", case.model.id) == []
    assert len(case.runtime.requests) == 2


def test_export_receipts_gate_downloads_and_followup_prompts(library):
    case = library
    secondary._disable_lists(case, export_model="automatic")
    case.runtime.replies = [
        call(dict(operation="export_model", args=dict(modelId=case.other.id))),
        PiReply("Download", ()),
        PiReply("Continued", ()),
        PiReply("Next", ()),
    ]
    case.run()
    _restart(case)
    before = case.service.snapshot("alice", case.chat["id"])
    assert case.other.id in before["activity"][0]["result"]["url"]
    prompt = secondary._next_turn(case, before["revision"])
    assert case.other.id in str(prompt) and "sourceProof" not in str(prompt)
    case.change("model")
    after = case.service.snapshot("alice", case.chat["id"])
    assert "Continued" not in str(after) and "result" not in after["activity"][0]
    assert after["activity"][0]["status"] == "succeeded"
    assert case.other.id not in str(secondary._next_turn(case, after["revision"]))


def test_restarted_followup_only_advances_its_own_revision_then_deletes_once(library):
    case = library
    secondary._disable_lists(case)
    case.runtime.replies = [
        secondary._read(case.other),
        call(secondary._update(case.other)),
        call(secondary._delete(case.other)),
    ]
    case.run()
    _restart(case)
    waiting = inventory.decide(case, True)
    assert waiting["status"] == "waiting_approval"
    assert case.services.models.get("alice", case.other.id).explore_revision == 2
    _restart(case)
    done = inventory.decide(case, True)
    assert done["status"] == "idle" and "deleted" in done["messages"][-1]["text"]
    assert [(r["operation"], r["status"]) for r in done["activity"]] == [
        ("get_model", "succeeded"),
        ("update_explore", "succeeded"),
        ("delete_model", "succeeded"),
    ]
    assert len(case.runtime.requests) == 3
    assert case.other.id not in str(done)


def test_restarted_review_never_substitutes_newly_visible_inventory(
    library, monkeypatch
):
    case = library
    _propose(case, implicit=True)
    _restart(case)
    new = case.services.connections.create(
        "alice",
        inventory.PostgresConnectionCreate(
            name="Later", host="other", database="later", username="reader"
        ),
    )

    def bounded(owner, keys=None):
        assert keys is not None
        return original(owner, keys)

    original = case.services.models.list
    monkeypatch.setattr(case.services.models, "list", bounded)
    assert inventory.decide(case, True)["status"] == "idle"
    assert new.id not in str(case.runtime.requests[-1])


@pytest.mark.parametrize("operation", ["plan_tile", "get_dashboard"])
def test_selected_viewer_projection_and_empty_plans_are_live(
    viewer, monkeypatch, operation
):
    case = viewer
    monkeypatch.setattr(reports, "_plan_tile", lambda *args: (None, {}))
    args = {"tileId": "tile"} if operation == "plan_tile" else {}
    case.runtime.replies = [
        inventory.dashboard_call(operation, args),
        PiReply("Live projection", ()),
    ]
    saved = case.run()
    if operation == "plan_tile":
        _restart(case)
        saved = inventory.decide(case, True, "viewer", case.report.request)
    assert saved["status"] == "idle" and saved["activity"][-1]["status"] == "succeeded"
    assert "Live projection" not in str(saved)
    assert "Live projection" in str(
        case.service.snapshot("viewer", case.chat["id"], case.report.request)
    )
    case.grants[0]["can_drill"] = True
    assert "Live projection" not in str(
        case.service.snapshot("viewer", case.chat["id"], case.report.request)
    )


def test_author_catalog_before_later_review_stays_temporary_after_restart(report):
    case = _author(
        report,
        [
            inventory.dashboard_call("get_dashboard"),
            inventory.dashboard_call("plan_tile", {"tileId": "tile"}),
            PiReply("Catalog answer", ()),
        ],
    )
    assert _send_author(case)["status"] == "waiting_approval"
    _restart(case)
    saved = inventory.decide(case, False, "author", report.request)
    assert saved["status"] == "idle" and "Catalog answer" not in str(saved)
    assert "Catalog answer" in str(
        case.service.snapshot("author", saved["id"], report.request)
    )


def test_live_failure_text_is_not_saved_in_chat_or_chat_list(report):
    detail = "only_in_live_fields"
    case = _author(
        report, [inventory.dashboard_call("get_dashboard"), RuntimeError(detail)]
    )
    saved = _send_author(case)
    assert "modelFields" in str(case.runtime.requests[-1])
    assert saved["status"] == "failed" and saved["error"]
    assert detail not in str(saved)
    assert detail not in str(case.service.list("author", scope=report.request))


@pytest.mark.parametrize("change", ["model", "none"])
def test_secondary_model_first_named_in_proposal_keeps_its_revision(library, change):
    case = library
    secondary._disable_lists(case)
    case.runtime.replies = [
        call(
            dict(
                operation="create_preview",
                args=dict(modelId=case.other.id, name="Preview", explore={}),
            )
        ),
        PiReply("Done", ()),
    ]
    case.run()
    assert case.other.id not in str(case.runtime.requests[0])
    assert case.other.id in str(
        case.service.snapshot("alice", case.chat["id"])["pending"]
    )
    _restart(case)
    case.change(change)
    pending = case.service.snapshot("alice", case.chat["id"])["pending"]
    saved = inventory.decide(case, True)
    previews = case.services.models.list_previews("alice", case.other.id)
    if change == "model":
        assert not previews and case.other.id not in str(pending)
        assert saved["status"] == "failed"
    else:
        assert len(previews) == 1 and case.other.id in str(pending)
        assert saved["status"] == "idle"


@pytest.mark.parametrize("change", ["definition", "layout", "explore", "none"])
def test_restarted_preview_keeps_the_selected_saved_revision_with_lists_off(
    library, change
):
    case = library
    secondary._disable_lists(case)
    case.runtime.replies = [
        call(
            dict(
                operation="create_preview",
                args=dict(name="Selected preview", explore={}),
            )
        ),
        PiReply("Saved preview", ()),
    ]
    case.run()
    _restart(case)
    models, key = case.services.models, case.model.id
    if change == "definition":
        models.update(
            "alice", key, dict(expectedRevision=1, name="Edited", definition={})
        )
    elif change == "layout":
        models.update_layout("alice", key, dict(expectedRevision=1, layout={}))
    elif change == "explore":
        models.update_explore(
            "alice", key, dict(expectedRevision=1, explore={"limit": 4})
        )
    review = case.service.snapshot("alice", case.chat["id"])["pending"]
    saved = inventory.decide(case, True)
    previews = models.list_previews("alice", key)
    if change == "none":
        assert review["actions"] and len(previews) == 1
        assert saved["messages"][-1]["text"] == "Saved preview"
    else:
        assert not review["actions"] and not previews
        assert saved["status"] == "failed" and len(case.runtime.requests) == 1
