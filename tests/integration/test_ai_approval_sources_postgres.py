"""A reopened JSONB conversation pins all sources before approved writes."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from schemii.common.admin_config import AiPolicy
from schemii.common.ai.conversation_store import ConversationStore
from schemii.common.ai.conversations import Conversations
from schemii.common.ai.pi import PiReply
from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.connections.service import ConnectionService
from schemii.schemoo import ai_tools
from schemii.schemoo.models import ExploreUpdate, ModelCreate
from schemii.schemoo.store import PostgresModelRepository
from tests.test_schemoo_ai_conversations import FakeRuntime, call


@pytest.mark.parametrize("changed", [False, True])
def test_reopened_review_retains_secondary_revision(postgres_metadata, changed):
    harness = postgres_metadata
    owner, factory = harness.owner_id, harness.connection_factory
    models = PostgresModelRepository(factory)
    connections = ConnectionService(harness.repositories.connections, (models,))
    policy = AiPolicy()
    services = NS(
        connections=connections,
        models=models,
        admin_config=NS(ai=policy),
        metadata=NS(limit_events=Mock()),
    )

    def create(name):
        source = connections.create(
            owner,
            PostgresConnectionCreate(
                name=name,
                host="application-postgres",
                database="application_data",
                username="application_user",
                password="unused",
            ),
        )
        return models.create(
            owner,
            ModelCreate(
                name=name,
                connection_id=source.id,
                database=source.database,
                namespace="public",
            ),
        )

    selected, other = create("Selected"), create("Other model")
    runtime = FakeRuntime(
        [
            call(dict(operation="get_model", args=dict(modelId=other.id))),
            call(
                dict(operation="create_preview", args=dict(name=other.name, explore={}))
            ),
            PiReply("Preview created", ()),
        ]
    )

    def reopen():
        return Conversations(
            ConversationStore(factory, policy, "schemoo"), runtime, services, ai_tools
        )

    service = reopen()
    chat = service.create(
        owner,
        dict(
            modelId=selected.id,
            providerId="openai",
            aiModelId="test",
            modes=dict(list_models="disabled", list_connections="disabled"),
        ),
    )
    key = chat["id"]
    turn = service.send(
        owner, key, dict(expectedRevision=chat["revision"], text="Save a preview")
    )
    service.run(owner, key, turn["turnId"])
    waiting = service.snapshot(owner, key)
    assert other.name in str(waiting["pending"]["actions"])
    if changed:
        models.update_explore(
            owner, other.id, ExploreUpdate(expected_revision=1, explore={"limit": 2})
        )
    restarted = reopen()
    snapshot = restarted.snapshot(owner, key)
    assert (other.name in str(snapshot)) is not changed
    assert "sourceProof" not in str(snapshot)
    decision = dict(
        expectedRevision=waiting["revision"],
        pendingId=waiting["pending"]["id"],
        approved=True,
    )
    turn, actions, rejected = restarted.approval(owner, key, decision)
    restarted.run(owner, key, turn["turnId"], actions, rejected)
    with pytest.raises(ApiProblem):
        service.approval(owner, key, decision)
    assert [p.name for p in models.list_previews(owner, selected.id)] == (
        [] if changed else [other.name]
    )
    saved = reopen().store.get(owner, key)
    assert saved["status"] == ("failed" if changed else "idle")
    assert len(runtime.requests) == (2 if changed else 3)
    assert other.name not in str(saved)
