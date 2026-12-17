"""A delayed review cancellation must not affect a replacement turn."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from schemii.common.admin_config import AiPolicy
from schemii.common.ai.conversation_store import ConversationStore
from schemii.common.ai.conversations import Conversations, now, uid
from schemii.common.api.errors import install_api_error_handlers
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.schemer import ai_routes as dashboard_routes
from schemii.schemoo import ai_routes as model_routes


@pytest.fixture(params=["schemoo", "schemer"])
def review(request):
    product = request.param
    subject = "modelId" if product == "schemoo" else "dashboardId"
    policy = AiPolicy()
    store = ConversationStore(None, policy, product, subject)
    service = Conversations(
        store,
        Mock(),
        SimpleNamespace(admin_config=SimpleNamespace(ai=policy)),
        SimpleNamespace(SUBJECT_KEY=subject),
    )
    key = uid("chat")
    pending = uid("approval")
    store.create(
        "alice",
        {
            "id": key,
            subject: uid(subject[:-2]),
            "updatedAt": now(),
            "messages": [],
            "activity": [],
            "revision": 5,
            "turnId": uid("turn"),
            "status": "waiting_approval",
            "pending": {"id": pending, "actions": []},
        },
    )
    service.continuations["alice", key] = object()
    service._query_cancellation.cancel = Mock()
    app = FastAPI()
    install_api_error_handlers(app)
    routes = model_routes if product == "schemoo" else dashboard_routes
    app.include_router(routes.router)
    setattr(app.state, f"{product}_ai", service)
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id="alice", authentication_source="local_prototype"
    )
    with TestClient(app) as client:
        yield SimpleNamespace(
            key=key,
            store=store,
            service=service,
            post=lambda **kw: client.post(
                f"/api/v1/{product}/ai/chats/{key}/cancel", **kw
            ),
            body={"pendingId": pending, "expectedRevision": 5},
        )


@pytest.mark.parametrize("race", ["new_turn", "new_review", "legacy", "wrong_id"])
def test_stale_cancel_has_no_side_effects(review, monkeypatch, race):
    original = review.store.update
    body = review.body.copy()
    if race == "legacy":
        del body["pendingId"]
    if race == "wrong_id":
        body["pendingId"] = uid("approval")
    winner = []

    def competing_update(owner, key, change, expected=None):
        # Another writer wins after the service loads the chat for access checks.
        if race != "wrong_id":
            original(owner, key, lambda chat: chat.update(status="idle", pending=None))
            new_review = race == "new_review"
            original(
                owner,
                key,
                lambda chat: chat.update(
                    status="waiting_approval" if new_review else "working",
                    pending={"id": uid("approval")} if new_review else None,
                    turnId=uid("turn"),
                ),
            )
        winner.append(review.store.get(owner, key))
        return original(owner, key, change, expected)

    monkeypatch.setattr(review.store, "update", competing_update)
    response = review.post(json=body)
    assert response.status_code == 409
    assert review.store.get("alice", review.key) == winner[0]
    assert ("alice", review.key) in review.service.continuations
    review.service.runtime.cancel.assert_not_called()
    review.service._query_cancellation.cancel.assert_not_called()


def test_current_review_cancels_once_without_resuming_the_provider(review):
    turn = review.store.get("alice", review.key)["turnId"]
    response = review.post(json=review.body)
    assert response.status_code == 200
    assert response.json()["pending"] is None
    assert response.json()["revision"] == 6
    assert review.post(json=review.body).status_code == 409
    assert not review.service.continuations
    review.service.runtime.run.assert_not_called()
    review.service.runtime.cancel.assert_called_once_with("alice", turn)
    review.service._query_cancellation.cancel.assert_called_once_with(
        "alice", review.key, turn
    )


def test_incomplete_review_identity_cannot_become_an_unconditional_stop(review):
    assert review.post(json={"pendingId": review.body["pendingId"]}).status_code == 422
    assert review.store.get("alice", review.key)["revision"] == 5
    assert review.post().status_code == 200  # Existing bodyless owner cleanup.


def test_current_working_turn_accepts_stop_without_pending_id(review):
    active = review.store.update(
        "alice", review.key, lambda chat: chat.update(status="working", pending=None)
    )
    body = {"expectedRevision": active["revision"]}
    assert review.post(json={**review.body, **body}).status_code == 409
    assert review.post(json=body).status_code == 200
    review.service.runtime.cancel.assert_called_once_with("alice", active["turnId"])
