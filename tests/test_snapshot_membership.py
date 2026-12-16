"""Admin account and role writes against disposable, real snapshot files."""

from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import replace
import sqlite3
from unittest.mock import Mock

import pytest

from schemii.common.auth.service import PROVISIONER_ROLE_ID, direct_role_id
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.service import ConnectionService
from schemii.common.sqlite.snapshots import SnapshotRegistry
from tests.test_snapshot_api import (
    _ACCOUNT,
    _ACCOUNTS,
    _ADMIN,
    _CAPS,
    _MANAGED,
    _PG,
    _REFERENCE,
    _ROLES,
    _application,
    _delete,
    _grant,
    admin as admin,
    profile as profile,
    registry as registry,
)
from tests.test_sqlite_snapshots import (
    _OTHER,
    _database,
    _manifest,
    _publish,
    _snapshot,
    root as root,
)


def _role(api, *profiles, members=()):
    response = api.post(
        _ROLES,
        json=dict(
            name="Readers",
            capabilities=_CAPS,
            connections=[_grant(p) for p in profiles],
            user_ids=list(members),
        ),
    )
    assert response.status_code == 201
    return response.json()["id"]


def _disable(api, monkeypatch):
    services = api.app.state.services
    disabled = ConnectionService(services.metadata.connections, ())
    disabled.set_authority(api.app.state.auth)
    monkeypatch.setattr(
        api.app.state, "services", replace(services, connections=disabled)
    )


def _retire(root, registry, tmp_path):
    root.chmod(0o700)
    for path in root.glob("*.sqlite3"):
        path.rename(tmp_path / path.name)
    _manifest(root, [])
    registry.refresh()


def _check_denied(api, role_id, status, code):
    user_id = api.post(_ACCOUNTS, json=_ACCOUNT).json()["id"]
    store = api.app.state.auth.store
    before = deepcopy(store.state)
    changes = dict(
        role_ids=[role_id],
        display_name="Changed",
        is_admin=True,
        direct_access={"capabilities": ["schemoo:access"]},
    )
    responses = (
        api.post(_ACCOUNTS, json={**_ACCOUNT, **changes, "username": "new-user"}),
        api.patch(f"{_ACCOUNTS}/{user_id}", json=changes),
    )
    assert [r.status_code for r in responses] == [status, status]
    for response in responses:
        assert response.json()["error"]["code"] == code
    with store.transaction() as after:
        assert after == before


@pytest.mark.parametrize(
    "condition, status, code",
    [
        ("disabled", 503, "target_backend_unavailable"),
        ("retired", 409, "snapshot_stale"),
        ("refreshed", 409, "snapshot_stale"),
    ],
)
def test_new_memberships_require_current_snapshots(
    admin, profile, root, registry, tmp_path, monkeypatch, condition, status, code
):
    role_id = _role(admin, profile)
    if condition == "disabled":
        _disable(admin, monkeypatch)
    elif condition == "retired":
        _retire(root, registry, tmp_path)
    else:
        root.chmod(0o700)
        _database(root).rename(tmp_path / "old")
        _publish(root, "B", generation=2)
        registry.refresh()
    _check_denied(admin, role_id, status, code)


def test_busy_membership_can_be_retried_after_unlock(monkeypatch, root):
    _publish(root)
    path = _database(root)
    path.chmod(0o600)
    with closing(sqlite3.connect(path, timeout=0)) as writer:
        path.chmod(0o440)
        api = _application(monkeypatch, SnapshotRegistry(root))
        snapshot = api.post(_ADMIN, json=_REFERENCE).json()
        role_id = _role(api, snapshot)
        writer.execute("BEGIN EXCLUSIVE")
        _check_denied(api, role_id, 503, "snapshot_busy")
        writer.rollback()
    assert (
        api.post(
            _ACCOUNTS, json={**_ACCOUNT, "username": "new-user", "role_ids": [role_id]}
        ).status_code
        == 201
    )


def test_another_role_cannot_supply_a_missing_snapshot_capability(admin, profile):
    role_id = _role(admin, profile)
    with admin.app.state.auth.store.transaction(write=True) as state:
        state["roles"][role_id]["capabilities"] = ["schemoo:access"]
    result = admin.post(
        _ACCOUNTS,
        json={
            **_ACCOUNT,
            "role_ids": [role_id],
            "direct_access": dict(capabilities=_CAPS, connections=[_grant(profile)]),
        },
    )
    assert result.status_code == 422
    assert admin.app.state.auth.store.state["roles"][role_id]["user_ids"] == []


@pytest.fixture
def pair(monkeypatch, root):
    _manifest(root, [_snapshot(root), _snapshot(root, "B", key=_OTHER)])
    registry = SnapshotRegistry(root)
    api = _application(monkeypatch, registry)
    first = api.post(_ADMIN, json=_REFERENCE).json()
    second = api.post(_ADMIN, json={**_REFERENCE, "snapshotId": _OTHER}).json()
    return api, registry, first, second


def test_join_checks_each_snapshot_outside_metadata_and_guards_commit(
    pair, monkeypatch
):
    api, _, first, second = pair
    managed = api.post(_MANAGED, json=_PG).json()
    role_id = _role(api, first, managed, second)
    plain = api.post(
        _ROLES, json=dict(name="Other", capabilities=["schemoo:access"])
    ).json()["id"]
    auth = api.app.state.auth
    actor = api.get("/api/v1/auth/me").json()["user"]["id"]
    service = api.app.state.services.connections
    guard = service.snapshot_grant_guard
    operation = service.check_managed_operation
    transaction = auth.store.transaction
    events = []
    in_transaction = False

    @contextmanager
    def observe_transaction(write=False):
        nonlocal in_transaction
        assert not in_transaction
        in_transaction = True
        try:
            with transaction(write=write) as state:
                yield state
            if write:
                events.append("commit")
        finally:
            in_transaction = False

    @contextmanager
    def observe_guard():
        with guard():
            events.append("guard")
            yield
            events.append("release")

    def observe_operation(user, key, op):
        assert not in_transaction
        assert user == actor and op is TargetOperation.ASSIGN_ROLE
        events.append(key)
        return operation(user, key, op)

    monkeypatch.setattr(auth.store, "transaction", observe_transaction)
    monkeypatch.setattr(service, "snapshot_grant_guard", observe_guard)
    monkeypatch.setattr(service, "check_managed_operation", observe_operation)
    selection = {"role_ids": [role_id, plain]}
    account = api.post(_ACCOUNTS, json={**_ACCOUNT, **selection})
    assert account.status_code == 201
    expected = ["guard", first["id"], second["id"], "commit", "release"]
    assert events == expected
    user = account.json()["id"]
    url = f"{_ACCOUNTS}/{user}"
    assert auth.capabilities(user) == ["schemii:access", "schemoo:access"]
    assert auth.authorized_connection_ids(user, "schemii") == {
        first["id"],
        second["id"],
        managed["id"],
    }
    events.clear()
    assert api.patch(url, json={"role_ids": [plain]}).status_code == 200
    assert events == ["commit"]
    events.clear()
    assert api.patch(url, json=selection).status_code == 200
    assert events == expected
    _disable(api, monkeypatch)
    assert api.patch(url, json=selection).status_code == 200
    assert api.patch(url, json={"role_ids": []}).status_code == 200
    assert auth.capabilities(user) == []


def _before_write(monkeypatch, store, edit):
    """Commit a competing change just before the account/role writer sees its state."""
    transaction = store.transaction

    @contextmanager
    def interleave(write=False):
        if write:
            monkeypatch.setattr(store, "transaction", transaction)
            with transaction(write=True) as other:
                edit(other)
        with transaction(write=write) as state:
            yield state

    monkeypatch.setattr(store, "transaction", interleave)


@pytest.mark.parametrize("create", [False, True])
@pytest.mark.parametrize("initial", ["postgres", "snapshot"])
def test_membership_rejects_unreviewed_snapshot_at_commit(
    pair, monkeypatch, initial, create
):
    api, _, first, second = pair
    store = api.app.state.auth.store
    managed = api.post(_MANAGED, json=_PG).json()
    role_id = _role(api, managed if initial == "postgres" else first)
    if not create:
        user = api.post(_ACCOUNTS, json=_ACCOUNT).json()["id"]
    before = deepcopy(store.state)

    def extend(state):
        state["roles"][role_id]["connections"].append(_grant(second))

    _before_write(monkeypatch, store, extend)
    update = dict(role_ids=[role_id], display_name="New name", is_admin=True)
    if create:
        result = api.post(_ACCOUNTS, json={**_ACCOUNT, **update})
    else:
        result = api.patch(f"{_ACCOUNTS}/{user}", json=update)
    assert result.status_code == 409
    extend(before)
    assert store.state == before


def test_retained_membership_cannot_reinstate_a_concurrent_revocation(
    admin, profile, monkeypatch
):
    user = admin.post(_ACCOUNTS, json=_ACCOUNT).json()["id"]
    role_id = _role(admin, profile, members=[user])
    store = admin.app.state.auth.store

    def revoke(state):
        state["roles"][role_id]["user_ids"].remove(user)

    _before_write(monkeypatch, store, revoke)
    result = admin.patch(f"{_ACCOUNTS}/{user}", json={"role_ids": [role_id]})
    assert result.status_code == 409
    assert store.state["roles"][role_id]["user_ids"] == []


def test_provisioning_revoked_before_commit_does_not_add_member(
    admin, profile, monkeypatch
):
    role_id = _role(admin, profile)
    store = admin.app.state.auth.store
    actor = admin.get("/api/v1/auth/me").json()["user"]["id"]

    def demote(state):
        state["roles"][PROVISIONER_ROLE_ID]["user_ids"].remove(actor)
        state["users"][actor]["is_admin"] = False

    _before_write(monkeypatch, store, demote)
    result = admin.post(_ACCOUNTS, json={**_ACCOUNT, "role_ids": [role_id]})
    assert result.status_code == 403
    assert list(store.state["users"]) == [actor]
    assert store.state["roles"][role_id]["user_ids"] == []


def test_postgres_only_membership_needs_no_snapshot_or_profile_probe(
    admin, monkeypatch
):
    managed = admin.post(_MANAGED, json=_PG).json()
    role_id = _role(admin, managed)
    service = admin.app.state.services.connections
    for attr in ("snapshot_grant_guard", "check_managed_operation"):
        monkeypatch.setattr(service, attr, Mock(side_effect=AssertionError))
    account = admin.post(_ACCOUNTS, json={**_ACCOUNT, "role_ids": [role_id]})
    assert account.status_code == 201
    auth = admin.app.state.auth
    assert auth.authorized_connection_ids(account.json()["id"], "schemii") == {
        managed["id"]
    }


@pytest.mark.parametrize("direct", [True, False])
def test_remove_one_retired_grant_preserves_the_other_and_postgres(
    pair, root, tmp_path, direct
):
    api, registry, first, second = pair
    managed = api.post(_MANAGED, json=_PG).json()
    account = api.post(_ACCOUNTS, json=_ACCOUNT).json()
    user_id = account["id"]
    access = dict(
        capabilities=_CAPS, connections=[_grant(p) for p in (first, second, managed)]
    )
    if direct:
        url = f"{_ACCOUNTS}/{user_id}"
        assert api.patch(url, json={"direct_access": access}).status_code == 200
    else:
        role_id = _role(api, first, second, managed, members=[user_id])
    _retire(root, registry, tmp_path)
    access["connections"] = [_grant(managed), _grant(second)]
    if direct:
        result = api.patch(url, json={"direct_access": access})
    else:
        result = api.put(
            f"{_ROLES}/{role_id}",
            json=dict(name="Readers", user_ids=[user_id], **access),
        )
    assert result.status_code == 200
    auth = api.app.state.auth
    assert auth.authorized_connection_ids(user_id, "schemii") == {
        managed["id"],
        second["id"],
    }
    assert _delete(api, first).status_code == 204
    assert _delete(api, second).status_code == 409


@pytest.mark.parametrize("direct", [False, True])
def test_disabled_backend_allows_only_strict_reductions(pair, direct, monkeypatch):
    api, _, first, second = pair
    user = api.post(_ACCOUNTS, json=_ACCOUNT).json()["id"]
    actor = api.get("/api/v1/auth/me").json()["user"]["id"]
    managed = api.post(_MANAGED, json=_PG).json()
    inactive = {**_grant(managed), "allow_authoring": False}
    initial = dict(
        capabilities=_CAPS, connections=[inactive, _grant(first), _grant(second)]
    )
    reduced = dict(capabilities=_CAPS, connections=[_grant(second), inactive])
    if direct:
        url = f"{_ACCOUNTS}/{user}"
        assert api.patch(url, json={"direct_access": initial}).status_code == 200
        other = api.post(
            _ROLES, json=dict(name="More", capabilities=["schemoo:access"])
        ).json()["id"]

        def save(access, **changes):
            return api.patch(url, json=dict(direct_access=access, **changes))

        broaden = {"role_ids": [other]}
    else:
        role = dict(name="Readers", user_ids=[user])
        role_id = api.post(_ROLES, json={**role, **initial}).json()["id"]

        def save(access, **changes):
            return api.put(f"{_ROLES}/{role_id}", json={**role, **access, **changes})

        broaden = {"user_ids": [user, actor]}
    _disable(api, monkeypatch)
    before = deepcopy(api.app.state.auth.store.state)
    for result in (
        save(initial),
        save(reduced, **broaden),
        save({**reduced, "capabilities": [*_CAPS, "schemoo:access"]}),
        save({**reduced, "connections": [_grant(second), _grant(managed)]}),
    ):
        assert result.status_code == 503
        assert result.json()["error"]["code"] == "target_backend_unavailable"
    assert api.app.state.auth.store.state == before
    assert save(reduced).status_code == 200
    assert api.app.state.auth.authorized_connection_ids(user, "schemii") == {
        second["id"]
    }
    assert save(reduced).status_code == 503
    if not direct:
        assert save(reduced, user_ids=[]).status_code == 200
        assert api.app.state.auth.capabilities(user) == []


@pytest.mark.parametrize("direct", [False, True])
def test_reduction_cannot_restore_a_grant_removed_by_another_writer(
    pair, direct, monkeypatch
):
    api, _, first, second = pair
    user = api.post(_ACCOUNTS, json=_ACCOUNT).json()["id"]
    url = f"{_ACCOUNTS}/{user}"
    if direct:
        access = dict(capabilities=_CAPS, connections=[_grant(first), _grant(second)])
        assert api.patch(url, json={"direct_access": access}).status_code == 200
        role_id = direct_role_id(user)
    else:
        role_id = _role(api, first, second, members=[user])
    _disable(api, monkeypatch)
    store = api.app.state.auth.store

    def revoke(state):
        state["roles"][role_id]["connections"].remove(_grant(second))

    _before_write(monkeypatch, store, revoke)
    reduced = dict(capabilities=_CAPS, connections=[_grant(second)])
    if direct:
        result = api.patch(url, json={"direct_access": reduced})
    else:
        result = api.put(
            f"{_ROLES}/{role_id}", json=dict(name="Readers", user_ids=[user], **reduced)
        )
    assert result.status_code == 409
    assert store.state["roles"][role_id]["connections"] == [_grant(first)]
