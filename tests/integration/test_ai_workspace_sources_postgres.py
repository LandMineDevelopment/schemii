"""Retain the approved inventory during atomic import and layout writes."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from tests.integration.test_ai_migration_sources_postgres import writer_with_peer
from tests.integration.test_metadata_target_checks_postgres import _wait_for_writer
from tests.test_ai_workspace_sources import workspace_action

from schemii.common.api.errors import ApiProblem


@pytest.mark.parametrize("stage", ["import", "layout"])
@pytest.mark.parametrize("revoke", [False, True])
def test_workspace_approval_after_writer_lock(postgres_metadata, stage, revoke):
    actor = postgres_metadata.owner_id
    with writer_with_peer(postgres_metadata) as (
        service,
        profile,
        secondary,
        grant,
        factory,
    ):
        workspace, approve = workspace_action(service, actor, profile, secondary, stage)
        with ThreadPoolExecutor(max_workers=1) as executor:
            with postgres_metadata.connection_factory() as peer:
                if stage == "import":
                    peer.execute(
                        "SELECT id FROM metadata.users WHERE id=%s FOR UPDATE", (actor,)
                    )
                else:
                    peer.execute(
                        "SELECT id FROM schemii.workspaces WHERE id=%s FOR UPDATE",
                        (workspace.id,),
                    )
                pending = executor.submit(approve)
                _wait_for_writer(peer, pending)
                assert factory.admission_snapshot().active == 1
                if revoke:
                    peer.execute(
                        "UPDATE metadata.auth_role_connections SET allow_authoring=false WHERE role_id=%s AND connection_id=%s AND owner_id=%s",
                        grant,
                    )
            if revoke:
                with pytest.raises(ApiProblem) as denied:
                    pending.result(timeout=5)
                assert denied.value.code == (
                    "connection_changed" if stage == "import" else "target_changed"
                )
                assert service._workspaces.list(actor) == [workspace]
            else:
                result = pending.result(timeout=5)
                assert (
                    result.status == "succeeded"
                    and secondary.id not in result.model_dump_json()
                )
                if stage == "import":
                    assert (
                        result.result_summary["created"]
                        and len(service._workspaces.list(actor)) == 2
                    )
                else:
                    assert (
                        service._workspaces.get(actor, workspace.id).revision
                        == workspace.revision + 1
                    )
        state = factory.admission_snapshot()
        assert state.peak_active == 1 and state.active == state.rejected == 0
