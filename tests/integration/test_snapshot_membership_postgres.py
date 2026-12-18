"""Snapshot membership with independent identity writers on durable metadata."""

from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import pytest

from schemii.common.auth.routes import (
    AccountUpdate,
    RoleUpdate,
    update_account,
    update_role,
)
from schemii.common.auth.service import AuthService, PROVISION_CAPABILITY
from schemii.common.connections.operations import TargetOperation
from tests.integration.test_managed_snapshot_targets_postgres import _services
from tests.test_snapshot_service import _role
from tests.test_sqlite_snapshots import _KEY, _publish, root as root


@pytest.fixture
def snapshot_membership(postgres_metadata, root):
    _publish(root)
    factory = postgres_metadata.connection_factory
    auth, service = _services(postgres_metadata.repositories, root)
    peer = AuthService(factory, enabled=True, setup_token="unused")
    actor, user = uuid4().hex, postgres_metadata.owner_id
    admins, readers = uuid4().hex, uuid4().hex
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                auth=auth, services=SimpleNamespace(connections=service)
            )
        )
    )
    snapshot = None
    try:
        with auth.store.transaction(write=True) as state:
            for key in (actor, user):
                state["users"][key] = dict(
                    id=key,
                    username=key,
                    display_name=key,
                    password_hash="unused",
                    is_admin=False,
                    disabled=False,
                )
            state["roles"][admins] = _role(admins, actor, PROVISION_CAPABILITY)
        snapshot = service.register_snapshot(actor, _KEY, 1)
        with auth.store.transaction(write=True) as state:
            role = _role(readers, actor, "schemii:access")
            role["connections"].append(
                dict(
                    owner_id=snapshot.owner_id,
                    connection_id=snapshot.id,
                    allow_authoring=True,
                )
            )
            state["roles"][readers] = role
        yield request, actor, user, readers, snapshot, peer
    finally:
        with factory() as db:
            db.execute(
                "DELETE FROM metadata.auth_roles WHERE id IN (%s,%s)", (admins, readers)
            )
            if snapshot is not None:
                db.execute(
                    "DELETE FROM metadata.postgres_connections WHERE owner_id=%s AND id=%s",
                    (snapshot.owner_id, snapshot.id),
                )
            db.execute("DELETE FROM metadata.auth_audit WHERE actor_id=%s", (actor,))
            db.execute(
                "DELETE FROM metadata.auth_accounts WHERE user_id IN (%s,%s)",
                (actor, user),
            )
            db.execute("DELETE FROM metadata.users WHERE id=%s", (actor,))


def test_membership_rechecks_roles_after_releasing_metadata(
    snapshot_membership, postgres_metadata, monkeypatch
):
    request, actor, user, readers, snapshot, peer = snapshot_membership
    factory = postgres_metadata.connection_factory
    service = request.app.state.services.connections
    check = service.check_managed_operation

    def change_after_check(*args, **options):
        assert args == (actor, snapshot.id, TargetOperation.ASSIGN_ROLE)
        assert factory.admission_snapshot().active == 0
        result = check(*args, **options)
        assert factory.admission_snapshot().active == 0
        with peer.store.transaction(write=True) as state:
            state["roles"][readers]["capabilities"].append("schemoo:access")
        return result

    update = AccountUpdate(display_name="Reader", role_ids=[readers])
    with monkeypatch.context() as patch:
        patch.setattr(service, "check_managed_operation", change_after_check)
        with pytest.raises(HTTPException) as conflict:
            update_account(user, update, request, actor)
        assert conflict.value.status_code == 409
    assert peer.user(user)["display_name"] == user
    assert peer.capabilities(user) == []
    update_account(user, update, request, actor)
    assert peer.capabilities(user) == ["schemii:access", "schemoo:access"]
    assert peer.authorized_connection_ids(user, "schemii") == {snapshot.id}
    assert factory.admission_snapshot().peak_active == 1


@pytest.mark.parametrize("target", ["account", "role"])
def test_original_edit_is_rechecked_after_an_independent_commit(
    snapshot_membership, postgres_metadata, monkeypatch, target
):
    request, actor, user, readers, snapshot, peer = snapshot_membership
    factory = postgres_metadata.connection_factory
    service = request.app.state.services.connections
    check = service.check_managed_operation
    with peer.store.transaction() as state:
        role = state["roles"][readers]
        original = {
            key: role[key]
            for key in ("name", "user_ids", "capabilities", "connections", "dashboards")
        }

    def revoke_after_probe(*args, **options):
        assert args == (actor, snapshot.id, TargetOperation.ASSIGN_ROLE)
        result = check(*args, **options)
        assert factory.admission_snapshot().active == 0
        with peer.store.transaction(write=True) as state:
            if target == "account":
                state["users"][user]["disabled"] = True
            else:
                state["roles"][readers]["user_ids"].remove(actor)
        return result

    monkeypatch.setattr(service, "check_managed_operation", revoke_after_probe)
    with pytest.raises(HTTPException) as conflict:
        if target == "account":
            edit = AccountUpdate(
                expected=dict(
                    display_name=user,
                    is_admin=False,
                    disabled=False,
                    role_ids=[],
                    direct_access=dict(capabilities=[], connections=[], dashboards=[]),
                ),
                disabled=False,
                display_name="Reader",
                role_ids=[readers],
            )
            update_account(user, edit, request, actor)
        else:
            edit = RoleUpdate(**{**original, "name": uuid4().hex}, expected=original)
            update_role(readers, edit, request, actor)
    assert conflict.value.status_code == 409
    with peer.store.transaction() as state:
        assert state["users"][user]["disabled"] == (target == "account")
        assert state["users"][user]["display_name"] == user
        assert state["roles"][readers]["user_ids"] == (
            [actor] if target == "account" else []
        )
    assert factory.admission_snapshot().peak_active == 1


def test_selection_and_read_only_role_retry_see_independent_rename(
    snapshot_membership, postgres_metadata, monkeypatch
):
    request, actor, user, readers, snapshot, peer = snapshot_membership
    factory = postgres_metadata.connection_factory
    service = request.app.state.services.connections
    check = service.check_managed_operation
    with peer.store.transaction() as state:
        role = state["roles"][readers]
        grants = {
            key: role[key]
            for key in ("name", "capabilities", "connections", "dashboards")
        }
        original = {**grants, "user_ids": role["user_ids"]}
    retry = RoleUpdate(**original, expected=original)
    join = AccountUpdate(
        display_name="Reader",
        role_ids=[readers],
        expected_roles=[{"id": readers, **grants}],
    )
    renamed = uuid4().hex

    def rename_after_probe(*args, **options):
        assert args == (actor, snapshot.id, TargetOperation.ASSIGN_ROLE)
        assert factory.admission_snapshot().active == 0
        result = check(*args, **options)
        assert factory.admission_snapshot().active == 0
        with peer.store.transaction(write=True) as state:
            state["roles"][readers]["name"] = renamed
        return result

    def no_probe(*args, **kwargs):
        pytest.fail("A comparison or stale selection must not republish a grant")

    monkeypatch.setattr(service, "check_managed_operation", no_probe)
    assert update_role(readers, retry, request, actor)["name"] == original["name"]
    with monkeypatch.context() as patch:
        patch.setattr(service, "check_managed_operation", rename_after_probe)
        with pytest.raises(HTTPException) as conflict:
            update_account(user, join, request, actor)
        assert conflict.value.status_code == 409
    with pytest.raises(HTTPException) as stale_join:
        update_account(user, join, request, actor)
    with pytest.raises(HTTPException) as stale_retry:
        update_role(readers, retry, request, actor)
    assert stale_join.value.status_code == stale_retry.value.status_code == 409
    with peer.store.transaction() as state:
        assert state["roles"][readers]["name"] == renamed
        assert state["roles"][readers]["user_ids"] == [actor]
        assert state["users"][user]["display_name"] == user
    with factory() as db:
        assert not db.execute(
            "SELECT 1 FROM metadata.auth_audit WHERE actor_id=%s AND action IN ('role.save','account.update')",
            (actor,),
        ).fetchone()
    assert factory.admission_snapshot().peak_active == 1
