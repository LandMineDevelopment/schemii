"""Optimistic comparisons use only the original editable account or role fields."""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from schemii.common.auth.service import direct_role_id
from tests.test_snapshot_api import (
    _ACCOUNT,
    _ACCOUNTS,
    _CAPS,
    _MANAGED,
    _PG,
    _ROLES,
    _grant,
    admin as admin,
    profile as profile,
    registry as registry,
)
from tests.test_snapshot_membership import _before_write, _disable, _role
from tests.test_sqlite_snapshots import root as root


def _account(api, access):
    response = api.post(_ACCOUNTS, json={**_ACCOUNT, "direct_access": access})
    assert response.status_code == 201
    return response.json()["id"]


def _original(api, path, key):
    row = next(item for item in api.get(path).json() if item["id"] == key)
    fields = (
        ("display_name", "is_admin", "disabled", "role_ids", "direct_access")
        if path == _ACCOUNTS
        else ("name", "user_ids", "capabilities", "connections", "dashboards")
    )
    return {field: row[field] for field in fields}


def _save(api, path, key, expected, **changes):
    body = {**expected, **changes, "expected": expected}
    url = f"{path}/{key}"
    return api.patch(url, json=body) if path == _ACCOUNTS else api.put(url, json=body)


def test_stale_forms_cannot_reenable_account_or_restore_removed_grants(admin, profile):
    managed = admin.post(_MANAGED, json=_PG).json()
    access = dict(capabilities=_CAPS, connections=[_grant(managed), _grant(profile)])
    user = _account(admin, access)
    role = _role(admin, managed, profile, members=[user])
    account_before = _original(admin, _ACCOUNTS, user)
    role_before = _original(admin, _ROLES, role)
    # Older clients can still revoke without sending an expected projection.
    revoke = {"disabled": True, "role_ids": [], "direct_access": {}}
    assert admin.patch(f"{_ACCOUNTS}/{user}", json=revoke).status_code == 200
    assert admin.put(f"{_ROLES}/{role}", json={"name": "Readers"}).status_code == 200
    store = admin.app.state.auth.store
    before = deepcopy(store.state)
    account = _save(
        admin, _ACCOUNTS, user, account_before, display_name="Stale account"
    )
    shared = _save(admin, _ROLES, role, role_before, name="Stale role")
    assert [account.status_code, shared.status_code] == [409, 409]
    assert store.state == before


def test_stale_grants_conflict_even_after_their_postgres_target_was_removed(admin):
    managed = admin.post(_MANAGED, json=_PG).json()
    access = dict(capabilities=_CAPS, connections=[_grant(managed)])
    user = _account(admin, access)
    role = _role(admin, managed)
    account_before = _original(admin, _ACCOUNTS, user)
    role_before = _original(admin, _ROLES, role)
    assert (
        admin.patch(f"{_ACCOUNTS}/{user}", json={"direct_access": {}}).status_code
        == 200
    )
    assert admin.put(f"{_ROLES}/{role}", json={"name": "Readers"}).status_code == 200
    removed = admin.delete(
        f"{_MANAGED}/{managed['id']}", params={"expectedRevision": managed["revision"]}
    )
    assert removed.status_code == 204
    before = deepcopy(admin.app.state.auth.store.state)
    account = _save(admin, _ACCOUNTS, user, account_before)
    shared = _save(admin, _ROLES, role, role_before)
    assert [account.status_code, shared.status_code] == [409, 409]
    assert admin.app.state.auth.store.state == before


@pytest.mark.parametrize("path", [_ACCOUNTS, _ROLES])
def test_empty_snapshot_selection_cannot_overwrite_a_concurrent_addition(
    admin, profile, path, monkeypatch
):
    managed = admin.post(_MANAGED, json=_PG).json()
    access = dict(capabilities=_CAPS, connections=[_grant(managed)])
    if path == _ACCOUNTS:
        key = _account(admin, access)
        role = direct_role_id(key)
    else:
        key = role = _role(admin, managed)
    expected = _original(admin, path, key)
    store = admin.app.state.auth.store
    before = deepcopy(store.state)

    def add_snapshot(state):
        state["roles"][role]["connections"].append(_grant(profile))

    _before_write(monkeypatch, store, add_snapshot)
    response = _save(admin, path, key, expected)
    assert response.status_code == 409
    add_snapshot(before)
    assert store.state == before


@pytest.mark.parametrize("full_form", [True, False])
def test_expected_is_inert_during_disable_and_detects_stale_access_offline(
    admin, profile, monkeypatch, full_form
):
    access = dict(capabilities=_CAPS, connections=[_grant(profile)])
    user = _account(admin, access)
    role = _role(admin, profile, members=[user])
    expected = _original(admin, _ACCOUNTS, user)
    original_role = _original(admin, _ROLES, role)
    _disable(admin, monkeypatch)
    service = admin.app.state.services.connections
    monkeypatch.setattr(
        service, "check_managed_operation", Mock(side_effect=AssertionError)
    )
    body = dict(expected=expected, disabled=True)
    if full_form:
        body = {**expected, **body}
    assert admin.patch(f"{_ACCOUNTS}/{user}", json=body).status_code == 200
    assert admin.put(f"{_ROLES}/{role}", json={"name": "Readers"}).status_code == 200
    assert _save(admin, _ROLES, role, original_role).status_code == 409
    assert _save(admin, _ACCOUNTS, user, expected).status_code == 409
    current = _original(admin, _ACCOUNTS, user)
    assert current == {**expected, "disabled": True, "role_ids": []}
    assert (
        admin.patch(
            f"{_ACCOUNTS}/{user}", json={"expected": current, "direct_access": {}}
        ).status_code
        == 200
    )


def test_order_independent_expected_fields_are_never_persisted_or_returned(
    admin, profile
):
    managed = admin.post(_MANAGED, json=_PG).json()
    access = dict(
        capabilities=[*_CAPS, "schemoo:access"],
        connections=[_grant(profile), _grant(managed)],
    )
    user = _account(admin, access)
    actor = admin.get("/api/v1/auth/me").json()["user"]["id"]
    role = admin.post(
        _ROLES, json=dict(name="Readers", user_ids=[user, actor], **access)
    ).json()["id"]
    other_role = admin.post(_ROLES, json=dict(name="More", user_ids=[user])).json()[
        "id"
    ]
    account = _original(admin, _ACCOUNTS, user)
    assert set(account["role_ids"]) == {role, other_role}
    original = _original(admin, _ROLES, role)
    for grants in (account["direct_access"], original):
        grants["capabilities"].reverse()
        grants["connections"].reverse()
    account["role_ids"].reverse()
    original["user_ids"].reverse()
    responses = (
        admin.patch(
            f"{_ACCOUNTS}/{user}", json={"expected": account, "display_name": "New"}
        ),
        _save(admin, _ROLES, role, original, name="Renamed"),
    )
    for response in responses:
        assert response.status_code == 200
        assert "expected" not in response.json()
    state = admin.app.state.auth.store.state
    assert "expected" not in state["users"][user]
    assert "expected" not in state["roles"][role]
    assert _original(admin, _ACCOUNTS, user)["display_name"] == "New"
    assert _original(admin, _ROLES, role)["name"] == "Renamed"


@pytest.mark.parametrize("path", [_ACCOUNTS, _ROLES])
def test_revoked_membership_after_snapshot_probe_is_not_restored(
    admin, profile, path, monkeypatch
):
    access = dict(capabilities=_CAPS, connections=[_grant(profile)])
    user = _account(admin, access)
    role = _role(admin, profile, members=[user])
    key = user if path == _ACCOUNTS else role
    original = _original(admin, path, key)
    store = admin.app.state.auth.store
    service = admin.app.state.services.connections
    probe = Mock(wraps=service.check_managed_operation)
    monkeypatch.setattr(service, "check_managed_operation", probe)
    before = deepcopy(store.state)

    def revoke(state):
        probe.assert_called_once()
        state["roles"][role]["user_ids"].remove(user)

    _before_write(monkeypatch, store, revoke)
    assert _save(admin, path, key, original).status_code == 409
    revoke(before)
    assert store.state == before


def test_stale_scalar_patch_preserves_password_sessions_and_audit(admin, monkeypatch):
    user = admin.post(_ACCOUNTS, json=_ACCOUNT).json()["id"]
    expected = _original(admin, _ACCOUNTS, user)
    auth = admin.app.state.auth
    auth.login(_ACCOUNT["username"], _ACCOUNT["password"])
    before = deepcopy(auth.store.state)

    def rename(state):
        state["users"][user]["display_name"] = "Updated elsewhere"

    _before_write(monkeypatch, auth.store, rename)
    response = admin.patch(
        f"{_ACCOUNTS}/{user}",
        json={
            "expected": expected,
            "password": "replacement-password",
            "is_admin": True,
        },
    )
    assert response.status_code == 409
    rename(before)
    assert auth.store.state == before


def test_only_editable_fields_are_compared_and_required_on_opt_in(admin):
    user = admin.post(_ACCOUNTS, json=_ACCOUNT).json()["id"]
    role = _role(admin)
    account = _original(admin, _ACCOUNTS, user)
    shared = _original(admin, _ROLES, role)
    before = deepcopy(admin.app.state.auth.store.state)
    assert (
        admin.post(_ACCOUNTS, json={**_ACCOUNT, "expected": account}).status_code == 422
    )
    assert admin.post(_ROLES, json={**shared, "expected": shared}).status_code == 422
    for original in (
        None,
        {},
        {**account, "direct_access": {}},
        {**account, "password": "excluded"},
        {**account, "effective_capabilities": []},
        {**account, "role_ids": ["role"] * 1001},
    ):
        response = admin.patch(
            f"{_ACCOUNTS}/{user}", json={"expected": original, "disabled": True}
        )
        assert response.status_code == 422
    for original in (
        None,
        {},
        {**shared, "audit": []},
        {**shared, "user_ids": ["user"] * 1001},
    ):
        response = admin.put(f"{_ROLES}/{role}", json={**shared, "expected": original})
        assert response.status_code == 422
    for field in ("is_admin", "disabled"):
        stale = {**account, field: True}
        assert _save(admin, _ACCOUNTS, user, stale).status_code == 409
    assert _save(admin, _ROLES, role, {**shared, "name": "Old"}).status_code == 409
    assert admin.app.state.auth.store.state == before


@pytest.mark.parametrize("path", [_ACCOUNTS, _ROLES])
def test_dashboard_scope_and_rights_are_compared_without_opening_targets(admin, path):
    managed = admin.post(_MANAGED, json=_PG).json()
    if path == _ACCOUNTS:
        key = _account(admin, {"capabilities": _CAPS})
        role = direct_role_id(key)
    else:
        key = role = _role(admin)
    store = admin.app.state.auth.store
    with store.transaction(write=True) as state:
        rights = state["roles"][role]
        rights["capabilities"].append("schemer:access")
        rights["connections"] = [_grant(managed)]
        rights["dashboards"] = [
            dict(
                dashboard_id=report,
                owner_id="author",
                connection_id=managed["id"],
                connection_owner_id=_grant(managed)["owner_id"],
                can_export=True,
                can_drill=False,
            )
            for report in ("sales", "stock")
        ]
    original = _original(admin, path, key)
    access = original.get("direct_access", original)
    access["dashboards"].reverse()
    before = deepcopy(store.state)

    def clear(expected):
        if path == _ACCOUNTS:
            return admin.patch(
                f"{path}/{key}", json={"expected": expected, "direct_access": {}}
            )
        return admin.put(
            f"{path}/{key}", json={"expected": expected, "name": "Readers"}
        )

    for section, field, value in (
        ("connections", "allow_authoring", False),
        ("connections", "owner_id", "other"),
        ("dashboards", "owner_id", "other"),
        ("dashboards", "connection_owner_id", "other"),
        ("dashboards", "connection_id", "other"),
        ("dashboards", "dashboard_id", "other"),
        ("dashboards", "can_export", False),
        ("dashboards", "can_drill", True),
    ):
        stale = deepcopy(original)
        stale.get("direct_access", stale)[section][0][field] = value
        assert clear(stale).status_code == 409
    assert store.state == before
    assert clear(original).status_code == 200
