"""Reopen an assistant review and block its actual dashboard writer."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest

from schemii.common.admin_config import AiPolicy
from schemii.common.ai.conversation_store import ConversationStore
from schemii.common.ai.conversations import Conversations
from schemii.common.ai.pi import PiReply
from schemii.common.auth.service import AuthService
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.service import ConnectionService
from schemii.common.metadata.factory import create_metadata_repositories
from schemii.schemer import ai_tools
from schemii.schemer.dashboard_models import DashboardCreate
from schemii.schemer.dashboard_store import PostgresDashboardRepository
from schemii.schemoo.models import ModelCreate
from schemii.schemoo.store import PostgresModelRepository
from tests.integration.test_metadata_runtime_limits import MIGRATION_PACKAGES
from tests.integration.test_metadata_target_checks_postgres import _wait_for_writer
from tests.integration.test_model_grant_continuity_postgres import author
from tests.test_schemoo_ai_conversations import FakeRuntime, call


def _proposal(operation, **args):
    reply = call(dict(operation=operation, args=args))
    message = reply.assistant_message
    message["content"][0]["name"] = ai_tools.TOOL_NAME
    return PiReply(
        "",
        ((ai_tools.TOOL_NAME, reply.tool_calls[0][1]),),
        message,
        reply.tool_call_ids,
    )


@pytest.mark.parametrize("change", ["grant", "profile", "secondary", "session", "none"])
def test_dashboard_approval_after_row_wait(postgres_metadata, change):
    harness = postgres_metadata
    actor, token = harness.owner_id, uuid4().hex
    metadata = create_metadata_repositories(
        dict(harness.environment, SCHEMII_METADATA_MAXIMUM_CONNECTIONS="1"),
        migration_packages=MIGRATION_PACKAGES,
    )
    try:
        with author(harness, POOL) as (profile, role):
            with harness.connection_factory() as db:
                db.execute(
                    """UPDATE metadata.auth_roles
                       SET capabilities='["schemoo:access","schemer:access","schemer:author"]'
                       WHERE id=%s""",
                    (role,),
                )
                db.execute(
                    "INSERT INTO metadata.auth_sessions VALUES (%s,%s,extract(epoch FROM now())+300)",
                    (sha256(token.encode()).hexdigest(), actor),
                )
            factory = metadata.connection_factory
            auth = AuthService(factory, enabled=True, setup_token="unused")
            connections = ConnectionService(
                metadata.connections, (), target_policy=metadata.target_policy
            )
            connections.set_authority(auth)
            policy = AiPolicy()
            services = NS(
                connections=connections,
                models=PostgresModelRepository(factory),
                dashboards=PostgresDashboardRepository(factory),
                admin_config=NS(ai=policy, console=NS(maximum_statements_per_run=20)),
                metadata=NS(limit_events=Mock()),
                console=None,
            )
            request = NS(
                app=NS(state=NS(services=services, auth=auth)),
                cookies={"schemii_session": token},
            )
            model = services.models.create(
                actor,
                ModelCreate(
                    name="Sales",
                    connection_id=profile,
                    database="sales",
                    namespace="public",
                ),
                connection_owner_id=POOL,
            )
            selected, other = (
                services.dashboards.create(
                    actor,
                    DashboardCreate(name=name, model_id=model.id, model_revision=1),
                )
                for name in ("Before", "Other")
            )
            runtime = FakeRuntime(
                [
                    _proposal("list_dashboards"),
                    _proposal(
                        "update_dashboard",
                        expectedRevision=1,
                        name="After",
                        modelId=model.id,
                        modelRevision=1,
                    ),
                    PiReply("Saved", ()),
                ]
            )

            def reopen():
                return Conversations(
                    ConversationStore(factory, policy, "schemer", "dashboardId"),
                    runtime,
                    services,
                    ai_tools,
                    auth=auth,
                )

            service = reopen()
            chat = service.create(
                actor,
                dict(dashboardId=selected.id, providerId="openai", aiModelId="test"),
                request,
            )
            key = chat["id"]
            queued = service.send(
                actor, key, dict(expectedRevision=1, text="Rename the report"), request
            )
            service.run(actor, key, queued["turnId"])
            assert other.id in str(runtime.requests[-1])
            service = reopen()
            waiting = service.snapshot(actor, key, request)
            turn, actions, rejected = service.approval(
                actor,
                key,
                dict(
                    expectedRevision=waiting["revision"],
                    pendingId=waiting["pending"]["id"],
                    approved=True,
                ),
                request,
            )
            with ThreadPoolExecutor(max_workers=1) as worker:
                with harness.connection_factory() as peer:
                    peer.execute(
                        "SELECT id FROM schemer.dashboards WHERE owner_id=%s AND id=%s FOR UPDATE",
                        (actor, selected.id),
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
                    elif change == "secondary":
                        peer.execute(
                            "UPDATE schemer.dashboards SET revision=revision+1 WHERE owner_id=%s AND id=%s",
                            (actor, other.id),
                        )
                    elif change == "session":
                        peer.execute(
                            "DELETE FROM metadata.auth_sessions WHERE user_id=%s",
                            (actor,),
                        )
                pending.result(timeout=5)
            saved = service.store.get(actor, key)
            current = services.dashboards.get(actor, selected.id)
            if change == "none":
                assert current.revision == 2 and current.name == "After"
                assert saved["status"] == "idle" and len(runtime.requests) == 3
            else:
                assert current == selected
                assert saved["status"] == "failed" and len(runtime.requests) == 2
                assert saved["activity"][-1]["status"] == "failed"
            state = factory.admission_snapshot()
            assert state.peak_active == 1 and state.active == state.rejected == 0
    finally:
        metadata.close()
