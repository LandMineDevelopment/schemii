"""Retained product inventories must still belong to the caller at delivery."""

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

import test_assistant_target_operations
import test_schemer_ai
from schemii.common.ai import conversations
from schemii.common.ai.pi import PiReply
from schemii.common.api.errors import ApiProblem
from schemii.common.auth.service import AuthService
from schemii.common.connections.models import (
    PostgresConnectionCreate,
    PostgresConnectionUpdate,
)
from schemii.schemer import ai_tools as reports
from schemii.schemer.dashboard_models import DashboardCreate
from schemii.schemoo import ai_tools as models
from schemii.schemoo.models import ModelCreate
from test_schemoo_ai_conversations import FakeRuntime, call

model_chat = test_assistant_target_operations.model_chat
report = test_schemer_ai.report


@pytest.fixture
def library(model_chat):
    case = model_chat
    auth = AuthService(enabled=True, setup_token="unused")
    case.service.auth = auth
    case.services.connections.set_authority(auth)
    source = case.services.connections.create_schemii_owned(
        PostgresConnectionCreate(
            name="Restricted source",
            host="private-host",
            database="sales",
            username="reader",
            password="unused",
        )
    )
    with auth.store.transaction(write=True) as state:
        state["users"]["alice"] = dict(
            id="alice",
            username="alice",
            display_name="Alice",
            disabled=False,
            is_admin=False,
        )
        state["roles"]["staff"] = dict(
            id="staff",
            capabilities=["schemoo:access"],
            user_ids=["alice"],
            connections=[
                dict(
                    owner_id=source.owner_id,
                    connection_id=source.id,
                    allow_authoring=True,
                )
            ],
        )
    other = case.services.models.create(
        "alice",
        ModelCreate(
            name="Restricted model",
            connection_id=source.id,
            database="sales",
            namespace="public",
        ),
        connection_owner_id=source.owner_id,
    )

    def change(kind):
        if kind == "grant":
            with auth.store.transaction(write=True) as state:
                state["roles"]["staff"]["connections"].clear()
        elif kind == "profile":
            case.services.connections.update(
                source.owner_id,
                source.id,
                PostgresConnectionUpdate(expected_revision=1, name="Replacement"),
            )
        elif kind == "model":
            case.services.models.update_explore(
                "alice", other.id, {"expectedRevision": 1, "explore": {"limit": 7}}
            )
        else:
            assert kind == "none"

    case.source, case.other, case.change = source, other, change
    return case


def decide(case, approved, owner="alice", scope=None):
    previous = case.service.store.get(owner, case.chat["id"])
    assert previous["status"] == "waiting_approval"
    body = dict(
        expectedRevision=previous["revision"],
        pendingId=previous["pending"]["id"],
        approved=approved,
    )
    claimed, actions, rejected = case.service.approval(
        owner, case.chat["id"], body, scope
    )
    case.service.run(owner, case.chat["id"], claimed["turnId"], actions, rejected)
    with pytest.raises(ApiProblem):
        case.service.approval(owner, case.chat["id"], body, scope)
    return case.service.store.get(owner, case.chat["id"])


@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("change", ["grant", "profile", "model", "none"])
def test_cached_model_context_on_decision(library, approved, change):
    case = library
    case.runtime.replies.append(PiReply("Finished", ()))
    case.run()
    assert case.source.name in str(case.runtime.requests[0])
    assert case.other.id in str(case.runtime.requests[0])
    case.change(change)
    saved = decide(case, approved)
    if change == "none":
        assert len(case.runtime.requests) == 2 and saved["status"] == "idle"
        assert case.source.name in str(case.runtime.requests[1])
    else:
        assert len(case.runtime.requests) == 1
        assert saved["status"] == "failed" and "permission" in saved["error"].lower()
    model = case.services.models.get("alice", case.model.id)
    assert model.explore_revision == 1 + int(approved and change == "none")
    assert not case.service.active and not case.service.continuations


@pytest.mark.parametrize(
    "operation,change",
    [
        ("list_connections", "grant"),
        ("list_connections", "profile"),
        ("list_models", "grant"),
        ("list_models", "profile"),
        ("list_models", "model"),
        ("list_connections", "none"),
        ("list_models", "none"),
    ],
)
def test_reviewed_lists_pin_only_the_disclosed_entries(
    library, monkeypatch, operation, change
):
    case = library
    case.service.store.update(
        "alice",
        case.chat["id"],
        lambda value: value["modes"].update(
            {
                "list_models": "disabled",
                "list_connections": "disabled",
                operation: "ask",
            }
        ),
    )
    case.runtime.replies = [call(operation), PiReply("Done", ())]
    execute = models.execute_action

    def after_list(*args, **kwargs):
        result = execute(*args, **kwargs)
        assert case.source.id in str(result)
        case.change(change)
        return result

    monkeypatch.setattr(models, "execute_action", after_list)
    case.run()
    assert case.source.id not in str(case.runtime.requests[0])
    saved = decide(case, True)
    assert saved["activity"][0]["status"] == "succeeded"
    if change == "none":
        assert saved["status"] == "idle"
        assert case.source.id in str(case.runtime.requests[1])
        assert "private-host" not in str(case.runtime.requests)
    else:
        assert len(case.runtime.requests) == 1 and saved["status"] == "failed"


def test_unlisted_sources_cannot_block_an_unrelated_edit(library):
    case = library
    case.service.store.update(
        "alice",
        case.chat["id"],
        lambda value: value["modes"].update(
            list_models="disabled", list_connections="disabled"
        ),
    )
    case.runtime.replies.append(PiReply("Saved", ()))
    case.run()
    case.change("grant")
    saved = decide(case, True)
    assert saved["status"] == "idle" and saved["messages"][-1]["text"] == "Saved"
    assert case.source.id not in str(case.runtime.requests)
    assert case.services.models.get("alice", case.model.id).explore_revision == 2


def test_successful_mutation_then_revocation_keeps_one_receipt(library, monkeypatch):
    case = library
    original = case.services.models.update_explore
    writes = []

    def write(*args, **kwargs):
        saved = original(*args, **kwargs)
        writes.append(saved.explore_revision)
        case.change("grant")
        return saved

    monkeypatch.setattr(case.services.models, "update_explore", write)
    case.run()
    saved = decide(case, True)
    assert writes == [2] and saved["status"] == "failed"
    assert [r["status"] for r in saved["activity"]] == ["succeeded"]
    assert len(case.runtime.requests) == 1 and case.source.name not in str(saved)


def test_provider_admission_rechecks_after_wait(library):
    case = library
    sent = []

    def after_wait(*args, **kwargs):
        case.change("grant")
        if kwargs["is_authorized"]():
            sent.append(kwargs["messages"])
        return PiReply("Answer", ())

    case.runtime.run = after_wait
    case.run()
    assert not sent
    assert case.service.store.get("alice", case.chat["id"])["status"] == "failed"


@pytest.mark.parametrize("wait_for", ["models", "profiles"])
def test_picker_grant_is_checked_after_metadata_wait(library, monkeypatch, wait_for):
    case = library
    repository, method = (
        (case.services.models, "list")
        if wait_for == "models"
        else (case.services.connections._repository, "list_for_picker")
    )
    original = getattr(repository, method)
    reads = []

    def wait(owner, *args):
        rows = original(owner, *args)
        reads.append(owner)
        if (
            len(reads) == 2
        ):  # Final check of the first prompt, after building its context.
            case.change("grant")
        return rows

    monkeypatch.setattr(repository, method, wait)
    case.run()
    assert not case.runtime.requests
    assert case.service.store.get("alice", case.chat["id"])["status"] == "failed"


def test_temporary_derived_inventory_is_not_replayed_on_the_next_user_turn(library):
    case = library
    answer = f"Try {case.source.name} for {case.other.name}"
    case.runtime.replies = [PiReply(answer, ()), PiReply("Still available", ())]
    case.run()
    before = case.service.snapshot("alice", case.chat["id"])
    assert before["messages"][-1]["text"] == answer
    assert answer not in str(case.service.store.get("alice", case.chat["id"]))
    case.change("grant")
    assert answer not in str(case.service.snapshot("alice", case.chat["id"]))
    queued = case.service.send(
        "alice",
        case.chat["id"],
        dict(expectedRevision=before["revision"], text="Continue"),
    )
    case.service.run("alice", case.chat["id"], queued["turnId"])
    assert len(case.runtime.requests) == 2
    assert case.source.name not in str(case.runtime.requests[1])
    assert case.other.id not in str(case.runtime.requests[1])
    assert (
        case.service.store.get("alice", case.chat["id"])["messages"][-1]["text"]
        == "Still available"
    )


def test_newly_visible_connection_is_not_added_to_original_context(library):
    case = library
    case.runtime.replies.append(PiReply("Saved", ()))
    case.run()
    added = case.services.connections.create(
        "alice",
        PostgresConnectionCreate(
            name="Later", host="other", database="later", username="reader"
        ),
    )
    assert decide(case, True)["status"] == "idle"
    assert case.source.id in str(case.runtime.requests[1])
    assert added.id not in str(case.runtime.requests[1])


def test_final_synthesis_rechecks_inventory_after_compaction(library, monkeypatch):
    case = library
    case.service.policy = replace(case.service.policy, maximum_tool_rounds=1)
    case.runtime.replies = [call("list_models"), PiReply("Finished", ())]
    compact = conversations.final_response_messages

    def after_compaction(*args):
        messages = compact(*args)
        case.change("grant")
        return messages

    monkeypatch.setattr(conversations, "final_response_messages", after_compaction)
    case.run()
    saved = case.service.store.get("alice", case.chat["id"])
    assert saved["status"] == "failed" and "permission" in saved["error"].lower()
    assert len(case.runtime.requests) == 1


def dashboard_call(operation, args=None):
    reply = call({"operation": operation, "args": args or {}})
    message = reply.assistant_message
    message["content"][0]["name"] = reports.TOOL_NAME
    return PiReply(
        "", ((reports.TOOL_NAME, reply.tool_calls[0][1]),), message, reply.tool_call_ids
    )


@pytest.fixture
def viewer(report):
    report.services.metadata = NS(limit_events=Mock())
    auth = report.request.app.state.auth
    other = report.services.dashboards.create(
        "author",
        DashboardCreate(
            name="Restricted report", model_id=report.model.id, model_revision=1
        ),
    )
    (first,) = auth.dashboard_grants("viewer")
    grants = [first, dict(first, dashboard_id=other.id, role_id="other-role")]
    # Both grants intentionally resolve to the same effective profile.
    auth.dashboard_grants = lambda actor: deepcopy(grants) if actor == "viewer" else []
    auth.connection_grants = lambda actor: [
        dict(
            role_id=g["role_id"],
            owner_id=g["connection_owner_id"],
            connection_id=g["connection_id"],
        )
        for g in grants
    ]
    service, chat = test_schemer_ai._chat(report)
    runtime = service.runtime = FakeRuntime(
        [dashboard_call("list_dashboards"), PiReply("Finished", ())]
    )

    def run():
        queued = service.send(
            "viewer",
            chat["id"],
            {"expectedRevision": chat["revision"], "text": "My reports"},
            report.request,
        )
        service.run("viewer", chat["id"], queued["turnId"])
        return service.store.get("viewer", chat["id"])

    return NS(
        service=service,
        chat=chat,
        runtime=runtime,
        run=run,
        grants=grants,
        other=other,
        report=report,
    )


@pytest.mark.parametrize("change", ["grant", "role", "scope", "revision", "none"])
def test_each_dashboard_keeps_its_viewer_decision(viewer, monkeypatch, change):
    execute = reports.execute_action

    def after_list(*args, **kwargs):
        result = execute(*args, **kwargs)
        assert viewer.other.name in str(result)
        if change == "grant":
            viewer.grants.pop()
        elif change == "role":
            viewer.grants[-1]["role_id"] = "replacement-role"
        elif change == "scope":
            viewer.grants[-1]["can_drill"] = True
        elif change == "revision":
            viewer.report.services.dashboards.update(
                "author",
                viewer.other.id,
                dict(
                    name="New report",
                    expected_revision=1,
                    model_id=viewer.other.model_id,
                    model_revision=1,
                ),
            )
        return result

    monkeypatch.setattr(reports, "execute_action", after_list)
    saved = viewer.run()
    assert saved["activity"][0]["status"] == "succeeded"
    if change == "none":
        assert saved["status"] == "idle" and len(viewer.runtime.requests) == 2
        assert viewer.other.id in str(viewer.runtime.requests[1])
        assert "other-role" not in str(viewer.runtime.requests)
    else:
        assert len(viewer.runtime.requests) == 1
        assert saved["status"] == "failed" and "permission" in saved["error"].lower()
    assert viewer.other.name not in str(saved) and viewer.other.id not in str(saved)


@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("revoke", [True, False])
def test_viewer_list_survives_two_rounds_and_a_review_only_with_original_grant(
    viewer, approved, revoke
):
    case = viewer
    case.service.store.update(
        "viewer",
        case.chat["id"],
        lambda value: value["modes"].update(get_dashboard="ask"),
    )
    case.chat["revision"] += 1
    case.runtime.replies = [
        dashboard_call("list_dashboards"),
        dashboard_call("list_dashboards"),
        dashboard_call("get_dashboard"),
        PiReply(case.other.name, ()),
    ]
    case.run()
    assert len(case.runtime.requests) == 3
    assert case.other.name in str(case.runtime.requests[2])
    if revoke:
        case.grants.pop()
    saved = decide(case, approved, "viewer", case.report.request)
    assert case.other.name not in str(saved)
    if revoke:
        assert len(case.runtime.requests) == 3 and saved["status"] == "failed"
    else:
        assert len(case.runtime.requests) == 4 and saved["status"] == "idle"
        assert case.other.name in str(
            case.service.snapshot("viewer", case.chat["id"], case.report.request)
        )
        case.grants[-1]["can_export"] = True
        assert case.other.name not in str(
            case.service.snapshot("viewer", case.chat["id"], case.report.request)
        )


def test_stream_and_final_answer_require_the_same_viewer_scope(viewer):
    case = viewer
    observations = []

    def stream(*args, **kwargs):
        kwargs["on_text"](case.other.name)
        for _ in range(2):
            observations.append(
                case.service.snapshot("viewer", case.chat["id"], case.report.request)[
                    "stream"
                ]
            )
            case.grants[-1]["can_drill"] = True
        return PiReply(case.other.name, ())

    case.runtime.replies[-1] = stream
    saved = case.run()
    assert observations == [case.other.name, ""]
    assert saved["status"] == "failed" and case.other.name not in str(saved)


def test_selected_role_change_is_detected_without_a_list(viewer):
    def change_role(*args, **kwargs):
        viewer.grants[0]["role_id"] = "another-role"
        return PiReply("Old access", ())

    viewer.runtime.replies = [change_role]
    saved = viewer.run()
    assert saved["status"] == "failed" and "Old access" not in str(saved)


def test_nonselected_dashboard_checks_its_own_profile_revision(viewer, monkeypatch):
    connections = viewer.report.services.connections
    get = connections.get
    grant = viewer.grants[-1]
    other = get(grant["connection_owner_id"], grant["connection_id"]).model_copy(
        update={"id": "pg_" + "e" * 32}
    )
    grant["connection_id"] = other.id

    def profile(owner, key):
        if key == other.id:
            assert owner == grant["connection_owner_id"]
            return other
        return get(owner, key)

    execute = reports.execute_action

    def after_list(*args, **kwargs):
        nonlocal other
        result = execute(*args, **kwargs)
        assert viewer.other.id in str(result)
        other = other.model_copy(update={"revision": 2})
        return result

    monkeypatch.setattr(connections, "get", profile)
    monkeypatch.setattr(reports, "execute_action", after_list)
    saved = viewer.run()
    assert [r["status"] for r in saved["activity"]] == ["succeeded"]
    assert len(viewer.runtime.requests) == 1 and saved["status"] == "failed"


def test_author_update_advances_only_its_own_listed_dashboard_revision(report):
    report.state["actor"] = "author"
    report.services.metadata = NS(limit_events=Mock())
    service, chat = test_schemer_ai._chat(report, "author")
    body = report.dashboard.model_dump(
        mode="json",
        by_alias=True,
        exclude={"id", "owner_id", "revision", "created_at", "updated_at"},
    )
    service.runtime = FakeRuntime(
        [
            dashboard_call("list_dashboards"),
            dashboard_call(
                "update_dashboard", dict(body, name="New title", expectedRevision=1)
            ),
            PiReply("Saved", ()),
        ]
    )
    queued = service.send(
        "author",
        chat["id"],
        dict(expectedRevision=chat["revision"], text="Rename"),
        report.request,
    )
    service.run("author", chat["id"], queued["turnId"])
    saved = decide(NS(service=service, chat=chat), True, "author", report.request)
    assert saved["status"] == "idle"
    assert [r["status"] for r in saved["activity"]] == ["succeeded", "succeeded"]
    assert report.services.dashboards.get("author", report.dashboard.id).revision == 2
    assert len(service.runtime.requests) == 3
