"""Workspace writes must retain the source checks of their approved action."""

import pytest
from tests.test_ai_migration_sources import add_peer, approval_for
from tests.test_ai_profile_writers import approved_mutation, change_review
from tests.test_metadata_target_checks import ACTOR, _service, import_workspace

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import PostgresConnectionUpdate
from schemii.schemii.workspaces.models import WorkspaceCreateRecord


def workspace_action(service, actor, profile, secondary, stage, *, repo=None):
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
        repo=repo,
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


def metadata_action(service, actor, profile, peer, action, *, repo=None):
    workspace = None
    if action == "create":
        args = {"body": {"name": "Independent"}}
    else:
        workspace = import_workspace(service, actor, profile)
        args = {"workspaceId": workspace.id}
        if action == "update":
            args["body"] = {"expectedRevision": workspace.revision, "name": "Renamed"}
        else:
            args["expectedRevision"] = workspace.revision
    return workspace, approved_mutation(
        service, actor, action + "_workspace", args, peer, repo=repo
    )


@pytest.mark.parametrize("action", ["create", "update", "delete"])
@pytest.mark.parametrize(
    "loss", ["grant", "disabled", "revision", "policy", "cancel", "unchanged"]
)
def test_workspace_metadata_wait(monkeypatch, action, loss):
    service, profile = _service(managed=True)
    connections = service._connections._connections
    peer = add_peer(service, connections._auth, "author")
    workspace, review = metadata_action(
        service, ACTOR, profile, None if loss == "disabled" else peer, action
    )
    repo = service._workspaces
    before = repo.list(ACTOR)
    method = "rename" if action == "update" else action
    original = getattr(repo, method)

    def waited(*args, **kwargs):
        change_review(review, connections, peer, loss)
        return original(*args, **kwargs)

    monkeypatch.setattr(repo, method, waited)
    if loss == "unchanged":
        assert review.execute().status == "succeeded"
        assert repo.list(ACTOR) != before
        return
    with pytest.raises(ApiProblem) as denied:
        review.execute()
    if loss in {"policy", "cancel"}:
        assert denied.value.code == "ai_request_cancelled"
    assert repo.list(ACTOR) == before
    assert review.operations()[0].status == "failed"


@pytest.mark.parametrize("action", ["update", "delete"])
def test_workspace_target_revision_without_inventory(monkeypatch, action):
    service, profile = _service(managed=True)
    connections = service._connections._connections
    add_peer(service, connections._auth, "author")
    workspace, review = metadata_action(service, ACTOR, profile, None, action)
    repo = service._workspaces
    method = "rename" if action == "update" else action
    original = getattr(repo, method)

    def waited(*args, **kwargs):
        connections.update_schemii_owned(
            profile.id,
            PostgresConnectionUpdate(
                expected_revision=profile.revision, name=profile.name
            ),
        )
        return original(*args, **kwargs)

    monkeypatch.setattr(repo, method, waited)
    with pytest.raises(ApiProblem) as denied:
        review.execute()
    assert denied.value.code == "target_changed"
    assert repo.get(ACTOR, workspace.id) == workspace
    assert review.operations()[0].status == "failed"


def test_rename_keeps_confirmed_outcome_when_access_changes_after_save(monkeypatch):
    service, profile = _service(managed=True)
    auth = service._connections._connections._auth
    peer = add_peer(service, auth, "author")
    workspace, review = metadata_action(service, ACTOR, profile, peer, "update")
    repo = service._workspaces
    original = repo.rename

    def committed(*args, **kwargs):
        result = original(*args, **kwargs)
        with auth.store.transaction(write=True) as state:
            state["roles"]["author"]["connections"].clear()
        return result

    monkeypatch.setattr(repo, "rename", committed)
    receipt = review.execute()
    assert receipt.status == "succeeded" and receipt.result_summary is None
    assert repo.get(ACTOR, workspace.id).name == "Renamed"
    assert review.operations()[0].status == "succeeded"


def test_memory_rename_uses_workspace_then_profiles_then_authority(monkeypatch):
    service, profile = _service(managed=True)
    connections = service._connections._connections
    auth = connections._auth
    peer = add_peer(service, auth, "author")
    _, review = metadata_action(service, ACTOR, profile, peer, "update")
    seen = []
    roles = auth.store.memory_actor_roles

    def observed(actor):
        if service._workspaces._lock._is_owned():
            assert connections._repository._lock._is_owned()
            assert auth.store.lock._is_owned()
            seen.append(actor)
        return roles(actor)

    monkeypatch.setattr(auth.store, "memory_actor_roles", observed)
    assert review.execute().status == "succeeded"
    assert seen == [ACTOR]


@pytest.mark.parametrize("stage", ["import", "layout"])
@pytest.mark.parametrize("change", ["cancel", "policy", "unchanged"])
def test_turn_after_workspace_wait(monkeypatch, stage, change):
    service, profile = _service(managed=True)
    secondary = add_peer(service, service._connections._connections._auth, "author")
    workspace, approve = workspace_action(service, ACTOR, profile, secondary, stage)
    before = service._workspaces.list(ACTOR)
    baselines = dict(service._repository._baselines)
    holder, method = (
        (service._repository, "create_import_baseline")
        if stage == "import"
        else (service._workspaces, "update_layout")
    )
    original = getattr(holder, method)
    attempted = []

    def waited(*args, **kwargs):
        if stage == "import":
            attempted.append(kwargs["workspace_id"])
        approve.change(change)
        return original(*args, **kwargs)

    monkeypatch.setattr(holder, method, waited)
    if change == "unchanged":
        receipt = approve()
        assert receipt.status == "succeeded"
        if stage == "import":
            assert service._repository.current_baseline(ACTOR, attempted[0]) is not None
        else:
            assert (
                service._workspaces.get(ACTOR, workspace.id).revision
                == workspace.revision + 1
            )
        return
    with pytest.raises(ApiProblem) as denied:
        approve()
    assert denied.value.code == "ai_request_cancelled"
    assert approve.receipt().status == "failed"
    assert service._workspaces.list(ACTOR) == before
    assert service._repository._baselines == baselines
    if stage == "import":
        assert attempted and (ACTOR, attempted[0]) not in service._designs._designs
        assert (ACTOR, attempted[0]) not in service._designs._layouts
