"""A waiting metadata writer and a later worker use the same approved sources."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from tests.integration.test_metadata_target_checks_postgres import (
    _wait_for_writer,
    _writer,
)
from tests.test_ai_migration_sources import reopen, submission
from tests.test_metadata_target_checks import import_workspace, review
from tests.test_migration_execution import WORKER_ID

from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.models import PostgresConnectionCreate
from schemii.schemii.ai.repository import PostgresAiRepository
from schemii.schemii.migrations.models import MigrationReconciliationRequest
from schemii.schemii.migrations.repository import PostgresMigrationRepository
from schemii.schemii.migrations.service import MigrationServiceError


@contextmanager
def writer_with_peer(postgres_metadata):
    with _writer(postgres_metadata, managed=True) as (service, profile, role, factory):
        secondary = service._connections._connections.create(
            POOL,
            PostgresConnectionCreate(
                name="Peer",
                host="application-postgres",
                database="analytics",
                username="reader",
                password="unused",
            ),
        )
        grant = (role, secondary.id, POOL)
        try:
            with factory() as db:
                db.execute(
                    "INSERT INTO metadata.auth_role_connections VALUES (%s,%s,%s,true)",
                    grant,
                )
            yield service, profile, secondary, grant, factory
        finally:
            with postgres_metadata.connection_factory() as db:
                db.execute(
                    "DELETE FROM metadata.auth_role_connections WHERE role_id=%s AND connection_id=%s AND owner_id=%s",
                    grant,
                )
                db.execute(
                    "DELETE FROM metadata.postgres_connections WHERE id=%s AND owner_id=%s",
                    (secondary.id, POOL),
                )


def test_inventory_at_one_checkout_then_reopened_reservation(postgres_metadata):
    actor = postgres_metadata.owner_id
    with writer_with_peer(postgres_metadata) as (
        service,
        profile,
        secondary,
        grant,
        factory,
    ):
        workspace = import_workspace(service, actor, profile)
        plan = review(service, actor, workspace, 1)
        approve = submission(service, actor, plan, secondary)
        with ThreadPoolExecutor(max_workers=1) as executor:
            with postgres_metadata.connection_factory() as peer:
                peer.execute(
                    "SELECT id FROM schemii.workspaces WHERE id=%s FOR UPDATE",
                    (workspace.id,),
                )
                pending = executor.submit(approve)
                _wait_for_writer(peer, pending)
                assert factory.admission_snapshot().active == 1
                peer.execute(
                    "UPDATE metadata.auth_role_connections SET allow_authoring=false WHERE role_id=%s AND connection_id=%s AND owner_id=%s",
                    grant,
                )
            with pytest.raises(MigrationServiceError) as denied:
                pending.result(timeout=5)
            assert denied.value.code == "connection_changed"
        assert service.get_plan(actor, plan.id).status == "reviewable"
        assert service.list_executions(actor, workspace.id, 1) == []

        with factory() as db:
            db.execute(
                "UPDATE metadata.auth_role_connections SET allow_authoring=true WHERE role_id=%s AND connection_id=%s AND owner_id=%s",
                grant,
            )
        receipt = submission(service, actor, plan, secondary)()
        reopened = PostgresMigrationRepository(factory)
        queued = reopened.get_execution(actor, receipt.resource_id)
        assert queued.target_identity is None
        assert {source.profile_id for source in queued.assistant_sources} == {
            profile.id,
            secondary.id,
        }
        assert secondary.id not in receipt.model_dump_json()
        assert secondary.id not in queued.execution.model_dump_json()

        with factory() as db:
            db.execute(
                "UPDATE metadata.postgres_connections SET revision=revision+1 WHERE id=%s AND owner_id=%s",
                (secondary.id, POOL),
            )
        worker = reopen(service, reopened)
        work = worker.claim_next(WORKER_ID)
        assert work.record.assistant_sources == queued.assistant_sources
        terminal = worker.process(work)
        assert (terminal.status, terminal.commit_outcome, terminal.error_code) == (
            "failed",
            "rolled_back",
            "connection_changed",
        )
        assert not reopened.get_execution(actor, receipt.resource_id).assistant_sources
        assert worker.claim_next(WORKER_ID) is None
        service._postgres.execute_migration.assert_not_called()
        state = factory.admission_snapshot()
        assert state.peak_active == 1 and state.active == state.rejected == 0


def turn_after_lock(metadata, factory, approve, change, *, importing=False):
    """Stop the actual turn only after its operation is waiting on the metadata lock."""
    with ThreadPoolExecutor(max_workers=1) as executor:
        with metadata.connection_factory() as peer:
            if importing:
                peer.execute(
                    "SELECT id FROM metadata.users WHERE id=%s FOR UPDATE",
                    (approve.actor,),
                )
            else:
                peer.execute(
                    "SELECT id FROM schemii.workspaces WHERE owner_id=%s AND id=%s FOR UPDATE",
                    (approve.actor, approve.chat.workspace_id),
                )
            pending = executor.submit(approve)
            _wait_for_writer(peer, pending)
            assert factory.admission_snapshot().active == 1
            assert peer.execute(
                "SELECT 1 FROM schemii.ai_proposals WHERE owner_id=%s AND id=%s AND status='executing'",
                (approve.actor, approve.proposal.id),
            ).fetchone()
            if change == "cancel":
                peer.execute(
                    "UPDATE schemii.ai_turns SET status='cancelled',completed_at=clock_timestamp() WHERE owner_id=%s AND id=%s",
                    (approve.actor, approve.turn.id),
                )
            elif change == "policy":
                peer.execute(
                    "UPDATE schemii.ai_chats SET revision=revision+1 WHERE owner_id=%s AND id=%s",
                    (approve.actor, approve.chat.id),
                )
            else:
                assert change == "unchanged"
        return pending.result(timeout=5)


@pytest.mark.parametrize("change", ["cancel", "policy", "unchanged"])
def test_reservation_requires_original_turn_on_writer(postgres_metadata, change):
    actor = postgres_metadata.owner_id
    with writer_with_peer(postgres_metadata) as (
        service,
        profile,
        secondary,
        _,
        factory,
    ):
        workspace = import_workspace(service, actor, profile)
        plan = review(service, actor, workspace, 1)
        approve = submission(
            service, actor, plan, secondary, repo=PostgresAiRepository(factory)
        )
        if change == "unchanged":
            receipt = turn_after_lock(postgres_metadata, factory, approve, change)
            assert receipt.status == "succeeded"
            approve.change("cancel")
            record = PostgresMigrationRepository(factory).get_execution(
                actor, receipt.resource_id
            )
            assert record.execution.status == "reserved" and record.assistant_sources
            cancelled = service.reconcile_execution(
                actor,
                receipt.resource_id,
                MigrationReconciliationRequest(
                    expected_execution_revision=record.execution.revision
                ),
            )
            assert cancelled.error_code == "migration_never_started"
        else:
            with pytest.raises(MigrationServiceError) as denied:
                turn_after_lock(postgres_metadata, factory, approve, change)
            assert denied.value.code == "ai_request_cancelled"
            assert approve.receipt().status == "failed"
            assert service.get_plan(actor, plan.id).status == "reviewable"
            assert service.list_executions(actor, workspace.id, 1) == []
        service._postgres.execute_migration.assert_not_called()
        state = factory.admission_snapshot()
        assert state.peak_active == 1 and state.active == state.rejected == 0
