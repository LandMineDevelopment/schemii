"""Snapshot membership with independent identity writers on durable metadata."""

from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import pytest

from schemii.common.auth.routes import AccountUpdate, update_account
from schemii.common.auth.service import AuthService, PROVISION_CAPABILITY
from schemii.common.connections.operations import TargetOperation
from tests.integration.test_managed_snapshot_targets_postgres import _services
from tests.test_snapshot_service import _role
from tests.test_sqlite_snapshots import _KEY, _publish, root as root


def test_membership_rechecks_roles_after_releasing_metadata(
    postgres_metadata, root, monkeypatch
):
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
