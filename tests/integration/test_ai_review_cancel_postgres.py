"""The cancellation guard uses the current document in the writer transaction."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from schemii.common.admin_config import AiPolicy
from schemii.common.ai.conversation_store import ConversationStore
from schemii.common.ai.conversations import Conversations, now, uid
from schemii.common.ai.models import AiChatCancellation
from schemii.common.api.errors import ApiProblem


def test_stale_review_cannot_stop_another_writers_turn(postgres_metadata, monkeypatch):
    owner = postgres_metadata.owner_id
    policy = AiPolicy()
    store = ConversationStore(postgres_metadata.connection_factory, policy, "schemoo")
    peer = ConversationStore(postgres_metadata.connection_factory, policy, "schemoo")
    service = Conversations(
        store, Mock(), SimpleNamespace(admin_config=SimpleNamespace(ai=policy)), None
    )
    key, pending, turn = uid("chat"), uid("approval"), uid("turn")
    store.create(
        owner,
        dict(
            id=key,
            modelId=uid("model"),
            messages=[],
            activity=[],
            updatedAt=now(),
            revision=5,
            status="waiting_approval",
            pending={"id": pending},
        ),
    )
    read = store.get

    def read_then_replace(actor, chat_id):
        previous = read(actor, chat_id)
        peer.update(actor, chat_id, lambda v: v.update(status="idle", pending=None), 5)
        peer.update(
            actor, chat_id, lambda v: v.update(status="working", turnId=turn), 6
        )
        return previous

    monkeypatch.setattr(store, "get", read_then_replace)
    condition = AiChatCancellation(expectedRevision=5, pendingId=pending)
    with pytest.raises(ApiProblem) as exc:
        service.cancel(owner, key, condition=condition)
    assert exc.value.code == "ai_chat_revision_conflict"
    saved = peer.get(owner, key)
    assert (saved["revision"], saved["status"], saved["turnId"]) == (7, "working", turn)
    service.runtime.cancel.assert_not_called()
