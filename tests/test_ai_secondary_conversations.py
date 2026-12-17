"""Secondary resources need their own authority until the last disclosure."""

from hashlib import sha256
from time import time

import pytest

import test_ai_inventory_conversations as inventory
from schemii.common.ai.pi import PiReply
from schemii.common.api.errors import ApiProblem
from schemii.common.auth.service import AuthService
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.schemer import ai_tools as reports
from schemii.schemer.dashboard_models import DashboardCreate
from schemii.schemer.report_decision import inventory_decision
from schemii.schemoo.models import ModelCreate
from schemii.schemoo.store import ModelNotFoundError
from test_schemoo_ai_conversations import call

model_chat = inventory.model_chat
library = inventory.library
report = inventory.report
viewer = inventory.viewer


def _disable_lists(case, **modes):
    case.service.store.update(
        "alice",
        case.chat["id"],
        lambda value: value["modes"].update(
            list_models="disabled", list_connections="disabled", **modes
        ),
    )


def _read(model):
    return call({"operation": "get_model", "args": {"modelId": model.id}})


def _next_turn(case, revision):
    queued = case.service.send(
        "alice", case.chat["id"], dict(expectedRevision=revision, text="Continue")
    )
    case.service.run("alice", case.chat["id"], queued["turnId"])
    return case.runtime.requests[-1]


@pytest.mark.parametrize("review", ["none", "read", "later", "reject"])
@pytest.mark.parametrize("change", ["grant", "profile", "model"])
def test_explicit_secondary_read_is_temporary_even_without_lists(
    library, review, change
):
    case = library
    _disable_lists(case, get_model="ask" if review == "read" else "automatic")
    update = case.runtime.replies[0]
    answer = f"Read {case.other.name}"
    case.runtime.replies = [_read(case.other)]
    if review in {"later", "reject"}:
        case.runtime.replies.append(update)
    case.runtime.replies.extend([PiReply(answer, ()), PiReply("Next", ())])
    case.run()
    if review != "none":
        inventory.decide(case, review != "reject")
    saved = case.service.store.get("alice", case.chat["id"])
    assert saved["status"] == "idle"
    assert case.other.name not in str(case.runtime.requests[0])
    assert case.other.name in str(case.runtime.requests[-1])
    assert (
        case.service.snapshot("alice", case.chat["id"])["messages"][-1]["text"]
        == answer
    )
    assert case.other.name not in str(saved)
    case.change(change)
    assert case.other.name not in str(case.service.snapshot("alice", case.chat["id"]))
    assert case.other.name not in str(_next_turn(case, saved["revision"]))
    assert case.services.models.get("alice", case.model.id).explore_revision == 1 + (
        review == "later"
    )


def test_secondary_revision_changed_during_review_is_not_replayed(library):
    case = library
    _disable_lists(case)
    case.runtime.replies.insert(0, _read(case.other))
    case.runtime.replies.append(PiReply("Stale", ()))
    case.run()
    case.change("model")
    saved = inventory.decide(case, True)
    assert saved["status"] == "failed" and len(case.runtime.requests) == 2
    assert case.services.models.get("alice", case.model.id).explore_revision == 1


def test_selected_model_read_can_still_be_saved(library):
    case = library
    _disable_lists(case)
    case.runtime.replies = [_read(case.model), PiReply("Selected model", ())]
    case.run()
    saved = case.service.store.get("alice", case.chat["id"])
    assert saved["messages"][-1]["text"] == "Selected model"


def _delete(model, revision=1):
    return {
        "operation": "delete_model",
        "args": {"modelId": model.id, "expectedRevision": revision},
    }


@pytest.mark.parametrize("lists", [True, False])
@pytest.mark.parametrize("mode", ["ask", "automatic"])
def test_delete_finishes_once_without_reusing_cached_model(library, lists, mode):
    case = library
    if not lists:
        _disable_lists(case, delete_model=mode)
    else:
        case.service.store.update(
            "alice",
            case.chat["id"],
            lambda value: value["modes"].update(delete_model=mode),
        )
    case.runtime.replies = [
        _read(case.other),
        call(_delete(case.other)),
        PiReply("Finished", ()),
    ]
    case.run()
    if mode == "ask":
        inventory.decide(case, True)
    saved = case.service.store.get("alice", case.chat["id"])
    with pytest.raises(ModelNotFoundError):
        case.services.models.get("alice", case.other.id)
    assert [(r["operation"], r["status"]) for r in saved["activity"]] == [
        ("get_model", "succeeded"),
        ("delete_model", "succeeded"),
    ]
    assert saved["status"] == "idle" and not saved["error"]
    assert case.other.name not in str(saved) and not case.service.continuations
    assert case.other.name in str(case.runtime.requests[1])
    case.runtime.replies = [PiReply("Next", ())]
    _next_turn(case, saved["revision"])
    assert case.other.id not in str(case.runtime.requests[2:])
    assert case.other.name not in str(case.runtime.requests[2:])


def test_failed_delete_cannot_release_disclosed_model(library, monkeypatch):
    case = library
    case.runtime.replies = [call(_delete(case.other, 2)), PiReply("Stale", ())]
    case.run()
    delete = case.services.models.delete

    def conflict(*args, **kwargs):
        try:
            return delete(*args, **kwargs)
        finally:
            case.change("model")

    monkeypatch.setattr(case.services.models, "delete", conflict)
    saved = inventory.decide(case, True)
    assert [r["status"] for r in saved["activity"]] == ["failed"]
    assert saved["status"] == "failed" and len(case.runtime.requests) == 1


@pytest.mark.parametrize(
    "change", ["grant", "role", "scope", "connection", "ambiguous", "none"]
)
def test_last_provider_gate_checks_all_disclosed_roles_together(
    viewer, monkeypatch, change
):
    case = viewer
    third = case.report.services.dashboards.create(
        "author",
        DashboardCreate(name="Third", model_id=case.report.model.id, model_revision=1),
    )
    case.grants.append(
        dict(case.grants[-1], dashboard_id=third.id, role_id="third-role")
    )
    auth = case.report.request.app.state.auth
    authorize = reports.authorize
    checked, sent = [], []

    def during_last_check(*args, **kwargs):
        current = authorize(*args, **kwargs)
        if current.dashboard.id == case.report.dashboard.id:
            return current
        checked.append(current.dashboard.id)
        if len(checked) == 2:
            first = next(g for g in case.grants if g["dashboard_id"] == checked[0])
            if change == "grant":
                case.grants.remove(first)
            elif change == "role":
                first["role_id"] = "replacement"
            elif change == "scope":
                first["can_drill"] = True
            elif change == "connection":
                connections = auth.connection_grants
                auth.connection_grants = lambda actor: [
                    c for c in connections(actor) if c["role_id"] != first["role_id"]
                ]
            elif change == "ambiguous":
                case.grants.append(
                    dict(first, role_id="conflicting", connection_id="pg_" + "f" * 32)
                )
        return current

    def final_gate(*args, **kwargs):
        monkeypatch.setattr(reports, "authorize", during_last_check)
        if kwargs["is_authorized"]():
            sent.append(kwargs["messages"])
        return PiReply("Done", ())

    case.runtime.replies[-1] = final_gate
    saved = case.run()
    assert set(checked[:2]) == {case.other.id, third.id}
    if change == "none":
        assert len(sent) == 1 and case.other.id in str(sent) and third.id in str(sent)
        assert saved["status"] == "idle"
    else:
        assert not sent
        assert saved["status"] == "failed"


def test_reading_another_model_on_the_same_source_keeps_its_own_revision(library):
    case = library
    _disable_lists(case)
    peer = case.services.models.create(
        "alice",
        ModelCreate(
            name="Peer",
            connection_id=case.model.connection_id,
            database=case.model.database,
            namespace="public",
        ),
    )
    case.runtime.replies = [_read(peer), PiReply("Peer", ())]
    case.run()
    assert "Peer" in str(case.service.snapshot("alice", case.chat["id"]))
    assert "Peer" not in str(case.service.store.get("alice", case.chat["id"]))
    case.services.models.delete("alice", peer.id, 1)
    assert "Peer" not in str(case.service.snapshot("alice", case.chat["id"]))


def _update(model):
    return {
        "operation": "update_explore",
        "args": {"modelId": model.id, "expectedRevision": 1, "explore": {"limit": 11}},
    }


@pytest.mark.parametrize("concurrent_layout", ["before_save", "after_save", "none"])
def test_secondary_edit_advances_only_its_confirmed_revision(
    library, monkeypatch, concurrent_layout
):
    case = library
    _disable_lists(case)
    case.runtime.replies = [
        _read(case.other),
        call(_update(case.other)),
        PiReply(case.other.name, ()),
    ]
    case.run()
    update = case.services.models.update_explore

    def save(*args, **kwargs):
        if concurrent_layout == "before_save":
            case.services.models.update_layout(
                "alice", case.other.id, dict(expectedRevision=1, layout={})
            )
        result = update(*args, **kwargs)
        if concurrent_layout == "after_save":
            case.services.models.update_layout(
                "alice", case.other.id, dict(expectedRevision=1, layout={})
            )
        return result

    monkeypatch.setattr(case.services.models, "update_explore", save)
    saved = inventory.decide(case, True)
    current = case.services.models.get("alice", case.other.id)
    committed = concurrent_layout != "before_save"
    assert current.explore_revision == 1 + committed
    assert current.layout_revision == 1 + (concurrent_layout != "none")
    assert [r["status"] for r in saved["activity"]] == [
        "succeeded",
        "succeeded" if committed else "failed",
    ]
    assert case.other.name not in str(saved)
    if concurrent_layout != "none":
        assert len(case.runtime.requests) == 2 and saved["status"] == "failed"
    else:
        assert len(case.runtime.requests) == 3 and saved["status"] == "idle"
        assert case.other.name in str(case.service.snapshot("alice", case.chat["id"]))
        case.change("grant")
        assert case.other.name not in str(
            case.service.snapshot("alice", case.chat["id"])
        )


def test_approved_delete_then_unrelated_edit_complete_once(library):
    case = library
    case.runtime.replies = [call(_delete(case.other), _update(case.model))]
    case.run()
    saved = inventory.decide(case, True)
    assert (
        saved["status"] == "idle" and "deleted" in saved["messages"][-1]["text"].lower()
    )
    assert [r["status"] for r in saved["activity"]] == ["succeeded", "succeeded"]
    assert case.services.models.get("alice", case.model.id).explore_revision == 2
    assert len(case.runtime.requests) == 1


def test_revoked_secondary_stream_is_hidden_without_hiding_chat(library):
    case = library
    _disable_lists(case)
    streams = []

    def stream(*args, **kwargs):
        kwargs["on_text"](case.other.name)
        streams.append(case.service.snapshot("alice", case.chat["id"])["stream"])
        case.change("grant")
        streams.append(case.service.snapshot("alice", case.chat["id"])["stream"])
        return PiReply(case.other.name, ())

    case.runtime.replies = [_read(case.other), stream]
    case.run()
    assert streams == [case.other.name, ""]
    assert case.other.name not in str(case.service.store.get("alice", case.chat["id"]))


@pytest.mark.parametrize("approve", [True, False])
def test_secondary_grant_lost_while_waiting_blocks_native_resume(library, approve):
    case = library
    _disable_lists(case)
    case.runtime.replies.insert(0, _read(case.other))
    case.run()
    case.change("grant")
    with pytest.raises(ApiProblem) as error:
        inventory.decide(case, approve)
    assert error.value.status_code in {403, 404}
    assert len(case.runtime.requests) == 2
    assert case.services.models.get("alice", case.model.id).explore_revision == 1
    case.service.cancel("alice", case.chat["id"])
    assert not case.service.continuations


def test_delete_selected_subject_ends_the_batch(library):
    case = library
    case.runtime.replies = [call(_delete(case.model), _update(case.other))]
    case.run()
    saved = inventory.decide(case, True)
    assert [r["status"] for r in saved["activity"]] == ["succeeded"]
    assert (
        saved["status"] == "idle" and "deleted" in saved["messages"][-1]["text"].lower()
    )
    assert case.services.models.get("alice", case.other.id).explore_revision == 1
    assert len(case.runtime.requests) == 1


def test_actor_inventory_keeps_private_managed_and_viewer_roles_distinct(
    monkeypatch, report
):
    auth = AuthService(enabled=True, setup_token="unused")
    connection = dict(connection_id="source", owner_id=POOL, allow_authoring=True)
    grant = dict(
        owner_id="publisher",
        dashboard_id="report",
        connection_owner_id=POOL,
        connection_id="source",
        can_drill=False,
        can_export=False,
    )
    owned = {"private": ("viewer", "local"), "managed": (POOL, "source")}
    shared = {"report": dict(grant, role_id="view")}
    with auth.store.transaction(write=True) as state:
        state["users"]["viewer"] = dict(
            id="viewer",
            username="viewer",
            display_name="Viewer",
            disabled=False,
            is_admin=False,
        )
        state["sessions"][sha256(b"session").hexdigest()] = dict(
            user_id="viewer", expires_at=time() + 60
        )
        state["roles"]["view"] = dict(
            id="view",
            capabilities=["schemer:access"],
            user_ids=["viewer"],
            connections=[connection],
            dashboards=[grant],
        )
        state["roles"]["author"] = dict(
            id="author",
            capabilities=["schemer:author"],
            user_ids=["viewer"],
            connections=[connection],
            dashboards=[grant],
        )
        state["roles"]["unrelated"] = dict(id="unrelated", user_ids=["someone-else"])

    def current(token="session"):
        return inventory_decision(
            report.services, auth, "viewer", token, owned, shared
        )[0]

    monkeypatch.setattr(
        auth, "read_snapshot", lambda: pytest.fail("unbounded account read")
    )
    assert current() == {"report", "private"}
    with auth.store.transaction(write=True) as state:
        state["roles"]["author"]["capabilities"].append("schemer:access")
        state["roles"]["view"]["connections"].clear()
    assert current() == {"managed", "private"}
    with auth.store.transaction(write=True) as state:
        state["roles"]["author"]["connections"][0]["allow_authoring"] = False
    assert current() == {"private"}
    assert not current("expired")
