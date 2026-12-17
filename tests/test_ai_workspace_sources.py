"""Workspace writes must retain the source checks of their approved action."""

import pytest
from tests.test_ai_migration_sources import add_peer, approval_for
from tests.test_metadata_target_checks import ACTOR, _service, import_workspace

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import PostgresConnectionUpdate
from schemii.schemii.workspaces.models import WorkspaceCreateRecord


def workspace_action(service, actor, profile, secondary, stage):
    if stage == "layout":
        workspace = import_workspace(service, actor, profile)
        operation = "update_browser_layout"
        args = {
            "workspaceId": workspace.id,
            "body": {
                "expectedRevision": workspace.revision,
                "expectedConnectionRevision": profile.revision,
                "tables": [{"name": "customers", "x": 12, "y": 30}],
            },
        }
    else:
        workspace = service._workspaces.create(
            actor, WorkspaceCreateRecord(name="Detached")
        )
        operation = "open_postgres_workspace"
        args = {"body": {"connectionId": profile.id, "namespace": "public"}}
    approve = approval_for(
        service,
        actor,
        workspace.id,
        secondary,
        "schemii_app_action",
        {"operation": operation, "args": args},
    )
    return workspace, approve


@pytest.mark.parametrize("stage", ["import", "layout"])
@pytest.mark.parametrize("change", ["grant", "revision", "unchanged"])
def test_approved_workspace_write_after_secondary_change(monkeypatch, stage, change):
    service, profile = _service(managed=True)
    connections = service._connections._connections
    auth = connections._auth
    secondary = add_peer(service, auth, role="author")
    workspace, approve = workspace_action(service, ACTOR, profile, secondary, stage)
    before = service._workspaces.list(ACTOR)
    baselines = dict(service._repository._baselines)

    def after_wait():
        if change == "grant":
            with auth.store.transaction(write=True) as state:
                state["roles"]["author"]["connections"].pop()
        elif change == "revision":
            connections.update_schemii_owned(
                secondary.id,
                PostgresConnectionUpdate(
                    expected_revision=secondary.revision, name=secondary.name
                ),
            )

    if stage == "import":
        original = service._designs.initialize

        def initialize(*args, **kwargs):
            created = original(*args, **kwargs)
            after_wait()
            return created

        monkeypatch.setattr(service._designs, "initialize", initialize)
    else:
        original = service._workspaces.update_layout

        def update(*args, **kwargs):
            after_wait()
            return original(*args, **kwargs)

        monkeypatch.setattr(service._workspaces, "update_layout", update)

    if change == "unchanged":
        receipt = approve()
        assert (
            receipt.status == "succeeded"
            and secondary.id not in receipt.model_dump_json()
        )
        if stage == "layout":
            assert (
                service._workspaces.get(ACTOR, workspace.id).revision
                == workspace.revision + 1
            )
        else:
            assert (
                receipt.result_summary["created"]
                and len(service._workspaces.list(ACTOR)) == 2
            )
        return
    with pytest.raises(ApiProblem) as denied:
        approve()
    assert denied.value.code == (
        "connection_changed" if stage == "import" else "target_changed"
    )
    assert service._workspaces.list(ACTOR) == before
    assert service._repository._baselines == baselines
