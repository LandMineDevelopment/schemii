"""Cross-chat result evidence in disposable PostgreSQL, with a scripted target."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from schemii.common.admin_config import AiPolicy
from schemii.common.ai.conversation_store import ConversationStore
from schemii.common.ai.conversations import Conversations
from schemii.common.ai.pi import PiReply
from schemii.common.auth.service import AuthService
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.connections.service import ConnectionService
from schemii.common.postgres.models import PostgresColumn
from schemii.schemii.console.repository import InMemoryConsoleRepository
from schemii.schemii.console.service import ConsoleService
from schemii.schemoo import ai_tools
from schemii.schemoo.catalog import ModelCatalogs
from schemii.schemoo.models import ExploreUpdate, ModelCreate
from schemii.schemoo.store import PostgresModelRepository
from tests.integration.test_model_grant_continuity_postgres import author
from tests.test_console import ConsolePostgresGateway
from tests.test_schemoo_ai_conversations import FakeRuntime, call


@pytest.mark.parametrize("change", ["grant", "model", "none"])
def test_page_and_later_review_retain_sources_in_jsonb(postgres_metadata, change):
    harness = postgres_metadata
    actor, factory = harness.owner_id, harness.connection_factory
    with author(harness, POOL) as (profile, role):
        auth = AuthService(factory, enabled=True, setup_token="unused")
        connections = ConnectionService(harness.repositories.connections, ())
        connections.set_authority(auth)
        models = PostgresModelRepository(factory)
        private = connections.create(
            actor,
            PostgresConnectionCreate(
                name="Private",
                host="application-postgres",
                database="sales",
                username="reader",
            ),
        )
        selected = models.create(
            actor,
            ModelCreate(
                name="Destination",
                connection_id=private.id,
                database="sales",
                namespace="public",
                definition=dict(
                    root="people",
                    nodes=[dict(id="people", table="people", label="People")],
                ),
                catalog_fingerprint="native",
            ),
        )
        other = models.create(
            actor,
            ModelCreate(
                name="Contributor",
                connection_id=profile,
                database="sales",
                namespace="public",
            ),
            connection_owner_id=POOL,
        )
        gateway = ConsolePostgresGateway()
        column = PostgresColumn(
            name="id", ordinal=1, data_type="integer", nullable=False
        )
        gateway.introspect = Mock(
            return_value=NS(
                tables=[NS(name="people", columns=[column])],
                relationships=[],
                fingerprint="native",
            )
        )
        policy = AiPolicy()
        console = ConsoleService(
            repository=InMemoryConsoleRepository(),
            connection_access=connections.for_product("schemii"),
            postgres=gateway,
            workspaces=None,
        )
        services = NS(
            connections=connections,
            models=models,
            postgres=gateway,
            console=console,
            model_catalogs=ModelCatalogs(),
            admin_config=NS(ai=policy),
            metadata=NS(limit_events=Mock()),
        )
        runtime = FakeRuntime([])

        def reopen():
            return Conversations(
                ConversationStore(factory, policy, "schemoo"),
                runtime,
                services,
                ai_tools,
                auth=auth,
            )

        def run(*replies):
            service = reopen()
            chat = service.create(
                actor,
                dict(
                    modelId=selected.id,
                    providerId="openai",
                    aiModelId="test",
                    modes=dict(
                        list_models="disabled",
                        list_connections="disabled",
                        execute_model="automatic",
                        get_result_page="automatic",
                    ),
                ),
            )
            runtime.replies = list(replies)
            key = chat["id"]
            turn = service.send(actor, key, dict(expectedRevision=1, text="Inspect"))
            service.run(actor, key, turn["turnId"])
            return service.snapshot(actor, key)

        first = run(
            call(dict(operation="get_model", args=dict(modelId=other.id))),
            call(
                dict(
                    operation="execute_model",
                    args=dict(
                        expectedRevision=1,
                        explore=dict(
                            root="people", fields=[dict(table="people", column="id")]
                        ),
                    ),
                )
            ),
            PiReply("Ready", ()),
        )
        execution = console.get_owned(actor, first["activity"][-1]["executionId"])
        assert execution.status == "succeeded"
        review = run(
            call(
                dict(
                    operation="get_result_page",
                    args=dict(
                        executionId=execution.id, resultId=execution.results[0].id
                    ),
                )
            ),
            call(
                dict(
                    operation="create_preview",
                    args=dict(name="Derived preview", explore={}),
                )
            ),
        )
        assert review["activity"][-1]["page"]["executionId"] == execution.id
        assert review["pending"]["actions"]
        if change == "grant":
            with factory() as db:
                db.execute(
                    "UPDATE metadata.auth_role_connections SET allow_authoring=false WHERE role_id=%s",
                    (role,),
                )
        if change == "model":
            models.update_explore(
                actor,
                other.id,
                ExploreUpdate(expected_revision=1, explore={"limit": 2}),
            )
        service = reopen()
        key = review["id"]
        snapshot = service.snapshot(actor, key)
        assert "sourceProof" not in str(snapshot)
        assert other.id not in str(snapshot)
        assert ("page" in snapshot["activity"][-1]) == (change == "none")
        assert bool(snapshot["pending"]["actions"]) == (change == "none")
        runtime.replies = [PiReply("Done", ())]
        decision = dict(
            expectedRevision=review["revision"],
            pendingId=review["pending"]["id"],
            approved=True,
        )
        turn, actions, rejected = service.approval(actor, key, decision)
        service.run(actor, key, turn["turnId"], actions, rejected)
        assert [item.name for item in models.list_previews(actor, selected.id)] == (
            ["Derived preview"] if change == "none" else []
        )
        assert len(gateway.executed) == 1
