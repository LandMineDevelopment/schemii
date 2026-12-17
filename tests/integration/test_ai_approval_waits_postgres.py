"""An unrelated model contributes data to a preview blocked on the destination."""

from concurrent.futures import ThreadPoolExecutor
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
from schemii.common.metadata.factory import create_metadata_repositories
from schemii.schemoo import ai_tools
from schemii.schemoo.models import ModelCreate
from schemii.schemoo.store import PostgresModelRepository
from tests.integration.test_metadata_runtime_limits import MIGRATION_PACKAGES
from tests.integration.test_metadata_target_checks_postgres import _wait_for_writer
from tests.integration.test_model_grant_continuity_postgres import author
from tests.test_schemoo_ai_conversations import FakeRuntime, call


@pytest.mark.parametrize("change", ["grant", "profile", "model", "none"])
def test_contributing_source_after_destination_lock(postgres_metadata, change):
    harness = postgres_metadata
    actor = harness.owner_id
    metadata = create_metadata_repositories(
        dict(harness.environment, SCHEMII_METADATA_MAXIMUM_CONNECTIONS="1"),
        migration_packages=MIGRATION_PACKAGES,
    )
    try:
        with author(harness, POOL) as (profile, role):
            factory = metadata.connection_factory
            auth = AuthService(factory, enabled=True, setup_token="unused")
            connections = ConnectionService(
                metadata.connections, (), target_policy=metadata.target_policy
            )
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
            destination = models.create(
                actor,
                ModelCreate(
                    name="Destination",
                    connection_id=private.id,
                    database="sales",
                    namespace="public",
                ),
            )
            contributor = models.create(
                actor,
                ModelCreate(
                    name="Managed",
                    connection_id=profile,
                    database="sales",
                    namespace="public",
                ),
                connection_owner_id=POOL,
            )
            policy = AiPolicy()
            services = NS(
                connections=connections,
                models=models,
                admin_config=NS(ai=policy),
                metadata=NS(limit_events=Mock()),
            )
            runtime = FakeRuntime(
                [
                    call(
                        dict(operation="get_model", args=dict(modelId=contributor.id))
                    ),
                    call(
                        dict(
                            operation="create_preview",
                            args=dict(name=contributor.name, explore={}),
                        )
                    ),
                    PiReply("Saved", ()),
                ]
            )

            def reopen():
                return Conversations(
                    ConversationStore(factory, policy, "schemoo"),
                    runtime,
                    services,
                    ai_tools,
                    auth=auth,
                )

            service = reopen()
            chat = service.create(
                actor,
                dict(
                    modelId=destination.id,
                    providerId="openai",
                    aiModelId="test",
                    modes=dict(list_models="disabled", list_connections="disabled"),
                ),
            )
            key = chat["id"]
            queued = service.send(
                actor, key, dict(expectedRevision=1, text="Save a preview")
            )
            service.run(actor, key, queued["turnId"])
            service = reopen()
            waiting = service.snapshot(actor, key)
            assert contributor.name in str(waiting["pending"]["actions"])
            turn, actions, rejected = service.approval(
                actor,
                key,
                dict(
                    expectedRevision=waiting["revision"],
                    pendingId=waiting["pending"]["id"],
                    approved=True,
                ),
            )
            with ThreadPoolExecutor(max_workers=1) as worker:
                with harness.connection_factory() as peer:
                    peer.execute(
                        "SELECT id FROM schemoo.models WHERE owner_id=%s AND id=%s FOR UPDATE",
                        (actor, destination.id),
                    )
                    pending = worker.submit(
                        service.run, actor, key, turn["turnId"], actions, rejected
                    )
                    _wait_for_writer(peer, pending)
                    assert factory.admission_snapshot().active == 1
                    if change == "grant":
                        peer.execute(
                            "UPDATE metadata.auth_role_connections SET allow_authoring=false WHERE role_id=%s",
                            (role,),
                        )
                    elif change == "profile":
                        peer.execute(
                            "UPDATE metadata.postgres_connections SET revision=revision+1 WHERE id=%s AND owner_id=%s",
                            (profile, POOL),
                        )
                    elif change == "model":
                        peer.execute(
                            "UPDATE schemoo.models SET explore_revision=explore_revision+1 WHERE id=%s AND owner_id=%s",
                            (contributor.id, actor),
                        )
                pending.result(timeout=5)
            saved = service.store.get(actor, key)
            previews = models.list_previews(actor, destination.id)
            if change == "none":
                assert [p.name for p in previews] == [contributor.name]
                assert saved["status"] == "idle" and len(runtime.requests) == 3
            else:
                assert not previews and saved["status"] == "failed"
                assert saved["activity"][-1]["status"] == "failed"
                assert len(runtime.requests) == 2
            assert models.get(actor, destination.id) == destination
            state = factory.admission_snapshot()
            assert state.peak_active == 1 and state.active == state.rejected == 0
    finally:
        metadata.close()
