"""Recheck a reviewed mutation after a real row lock on a capacity-one writer."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from tests.integration.test_ai_migration_sources_postgres import writer_with_peer
from tests.integration.test_metadata_target_checks_postgres import _wait_for_writer
from tests.test_ai_profile_writers import profile_action

from schemii.common.api.errors import ApiProblem
from schemii.schemii.ai.repository import PostgresAiRepository

WRITER_CASES = [
    ("create", "disabled"),
    ("create", "grant"),
    ("create", "unchanged"),
    ("update", "grant"),
    ("update", "revision"),
    ("update", "policy"),
    ("update", "unchanged"),
    ("delete", "disabled"),
    ("delete", "grant"),
    ("delete", "cancel"),
    ("delete", "unchanged"),
]


def check_waiting_writer(
    metadata, factory, review, target, grant, loss, *, workspace=False
):
    actor = metadata.owner_id
    with ThreadPoolExecutor(max_workers=1) as executor:
        with metadata.connection_factory() as peer:
            if target is None:
                peer.execute(
                    "SELECT id FROM metadata.users WHERE id=%s FOR UPDATE", (actor,)
                )
            elif workspace:
                peer.execute(
                    "SELECT id FROM schemii.workspaces WHERE owner_id=%s AND id=%s FOR UPDATE",
                    (actor, target.id),
                )
            else:
                peer.execute(
                    "SELECT id FROM metadata.postgres_connections WHERE owner_id=%s AND id=%s FOR UPDATE",
                    (actor, target.id),
                )
            pending = executor.submit(review.execute)
            _wait_for_writer(peer, pending)
            assert factory.admission_snapshot().active == 1
            if loss == "grant":
                peer.execute(
                    "UPDATE metadata.auth_role_connections SET allow_authoring=false WHERE role_id=%s AND connection_id=%s AND owner_id=%s",
                    grant,
                )
            elif loss == "revision":
                peer.execute(
                    "UPDATE metadata.postgres_connections SET revision=revision+1 WHERE id=%s AND owner_id=%s",
                    grant[1:],
                )
            elif loss == "disabled":
                peer.execute(
                    "UPDATE metadata.auth_accounts SET disabled=true WHERE user_id=%s",
                    (actor,),
                )
            elif loss == "policy":
                peer.execute(
                    "UPDATE schemii.ai_chats SET revision=revision+1 WHERE id=%s AND owner_id=%s",
                    (review.chat.id, actor),
                )
            elif loss == "cancel":
                peer.execute(
                    "UPDATE schemii.ai_turns SET status='cancelled', completed_at=clock_timestamp() WHERE id=%s AND owner_id=%s",
                    (review.turn.id, actor),
                )
        if loss == "unchanged":
            receipt = pending.result(timeout=5)
            assert receipt.status == "succeeded"
            assert grant[1] not in receipt.model_dump_json()
        else:
            with pytest.raises(ApiProblem) as denied:
                pending.result(timeout=5)
            if loss in {"policy", "cancel"}:
                assert denied.value.code == "ai_request_cancelled"
            else:
                assert denied.value.code in {"target_changed", "connection_not_found"}
            assert review.operations()[0].status == "failed"
    state = factory.admission_snapshot()
    assert state.peak_active == 1 and state.active == state.rejected == 0


@pytest.mark.parametrize(("action", "loss"), WRITER_CASES)
def test_profile_writer_after_lock(postgres_metadata, action, loss):
    actor = postgres_metadata.owner_id
    with writer_with_peer(postgres_metadata) as (service, _, secondary, grant, factory):
        connections = service._connections._connections
        assert not connections.list(actor)
        try:
            target, review = profile_action(
                service,
                actor,
                action,
                None if loss == "disabled" else secondary,
                repo=PostgresAiRepository(factory),
            )
            before = connections.list(actor)
            check_waiting_writer(
                postgres_metadata, factory, review, target, grant, loss
            )
            after = connections.list(actor)
            if loss == "unchanged":
                assert [item.name for item in after] == {
                    "create": ["New"],
                    "update": ["Edited"],
                    "delete": [],
                }[action]
            else:
                assert after == before
        finally:
            # This disposable actor began without any private profiles.
            with postgres_metadata.connection_factory() as db:
                db.execute(
                    "DELETE FROM metadata.postgres_connections WHERE owner_id=%s",
                    (actor,),
                )
