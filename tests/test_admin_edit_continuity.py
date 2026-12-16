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
from tests.test_snapshot_membership import _before_write, _disable, _role, pair as pair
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


def _selection(api, role):
    original = _original(api, _ROLES, role)
    del original["user_ids"]
    return {"id": role, **original}


def _join(api, user, role, reviewed):
    changes = dict(role_ids=[role], expected_roles=[reviewed], display_name="Updated")
    if user is None:
        return api.post(_ACCOUNTS, json={**_ACCOUNT, **changes})
    changes["expected"] = _original(api, _ACCOUNTS, user)
    return api.patch(f"{_ACCOUNTS}/{user}", json=changes)


@pytest.mark.parametrize("create", [True, False])
@pytest.mark.parametrize("initial", ["snapshot", "postgres"])
def test_replaced_role_is_rejected_before_any_grant_probe(
    pair, monkeypatch, create, initial
):
    api, _, first, second = pair
    if initial == "postgres":
        first = api.post(_MANAGED, json=_PG).json()
    role = _role(api, first)
    user = None if create else _account(api, {})
    reviewed = _selection(api, role)
    replacement = dict(name="Readers", capabilities=_CAPS, connections=[_grant(second)])
    assert api.put(f"{_ROLES}/{role}", json=replacement).status_code == 200
    store = api.app.state.auth.store
    before = deepcopy(store.state)
    monkeypatch.setattr(
        api.app.state.services.connections,
        "check_managed_operation",
        Mock(side_effect=AssertionError),
    )
    assert _join(api, user, role, reviewed).status_code == 409
    assert store.state == before


@pytest.mark.parametrize("create", [True, False])
@pytest.mark.parametrize("change", ["rename", "delete", "postgres"])
def test_selected_roles_are_checked_again_inside_account_writer(
    admin, profile, monkeypatch, change, create
):
    managed = admin.post(_MANAGED, json=_PG).json()
    role = _role(admin, managed if change == "postgres" else profile)
    reviewed = _selection(admin, role)
    user = None if create else _account(admin, {})
    store = admin.app.state.auth.store
    before = deepcopy(store.state)

    def compete(state):
        if change == "delete":
            del state["roles"][role]
        elif change == "rename":
            state["roles"][role]["name"] = "Different"
        else:
            state["roles"][role]["connections"][0]["allow_authoring"] = False

    _before_write(monkeypatch, store, compete)
    assert _join(admin, user, role, reviewed).status_code == 409
    compete(before)
    assert store.state == before


def test_guarded_role_retry_compares_without_republishing_grants(pair, monkeypatch):
    api, _, first, second = pair
    managed = api.post(_MANAGED, json=_PG).json()
    user = _account(api, {})
    role = _role(api, first, second, managed, members=[user])
    original = _original(api, _ROLES, role)
    _disable(api, monkeypatch)
    reduced = [_grant(second), _grant(managed)]
    assert _save(api, _ROLES, role, original, connections=reduced).status_code == 200
    current = _original(api, _ROLES, role)
    store = api.app.state.auth.store
    before = deepcopy(store.state)
    # A policy retry sends the role it already saved. It needs a current comparison only.
    with monkeypatch.context() as compare:
        compare.setattr(
            api.app.state.services.connections,
            "check_managed_operation",
            Mock(side_effect=AssertionError),
        )
        retry = _save(api, _ROLES, role, current, connections=reduced[::-1])
    assert retry.status_code == 200
    assert retry.json() == {"id": role, **current}
    assert store.state == before
    with store.transaction(write=True) as state:
        state["roles"][role]["name"] = "Competing rename"
    renamed = deepcopy(store.state)
    assert _save(api, _ROLES, role, current).status_code == 409
    assert store.state == renamed


def test_guarded_comparison_never_authorizes_an_edit(pair, monkeypatch):
    api, _, first, second = pair
    user = _account(api, {})
    role = _role(api, first)
    current = _original(api, _ROLES, role)
    _disable(api, monkeypatch)
    before = deepcopy(api.app.state.auth.store.state)
    for edit in (
        {"name": "Renamed"},
        {"user_ids": [user]},
        {"capabilities": [*_CAPS, "schemoo:access"]},
        {"connections": [_grant(first), _grant(second)]},
    ):
        assert _save(api, _ROLES, role, current, **edit).status_code == 503
        # Claiming the desired edit was already saved cannot turn it into a retry.
        assert _save(api, _ROLES, role, {**current, **edit}).status_code == 409
    assert api.put(f"{_ROLES}/{role}", json=current).status_code == 503
    duplicate = [_grant(first), _grant(first)]
    assert _save(api, _ROLES, role, current, connections=duplicate).status_code == 422
    assert api.app.state.auth.store.state == before


@pytest.mark.parametrize("create", [True, False])
def test_reviewed_selection_ignores_order_and_other_members_but_still_probes(
    admin, profile, monkeypatch, create
):
    managed = admin.post(_MANAGED, json=_PG).json()
    role = _role(admin, profile, managed)
    reviewed = _selection(admin, role)
    reviewed["connections"].reverse()
    actor = admin.get("/api/v1/auth/me").json()["user"]["id"]
    original = _original(admin, _ROLES, role)
    assert _save(admin, _ROLES, role, original, user_ids=[actor]).status_code == 200
    user = None if create else _account(admin, {})
    with monkeypatch.context() as offline:
        _disable(admin, offline)
        before = deepcopy(admin.app.state.auth.store.state)
        assert _join(admin, user, role, reviewed).status_code == 503
        assert admin.app.state.auth.store.state == before
    result = _join(admin, user, role, reviewed)
    assert result.status_code == (201 if create else 200)
    user = result.json()["id"]
    assert "expected_roles" not in result.json()
    assert "expected_roles" not in admin.app.state.auth.store.state["users"][user]
    assert set(_original(admin, _ROLES, role)["user_ids"]) == {user, actor}


def test_only_new_memberships_may_have_reviewed_roles(admin, profile, monkeypatch):
    user = _account(admin, {})
    retained = _role(admin, profile, members=[user])
    first = admin.post(_ROLES, json={"name": "First"}).json()["id"]
    second = admin.post(_ROLES, json={"name": "Second"}).json()["id"]
    one, two, old = (_selection(admin, key) for key in (first, second, retained))
    url = f"{_ACCOUNTS}/{user}"
    selection = dict(
        role_ids=[retained, first, second], expected=_original(admin, _ACCOUNTS, user)
    )
    _disable(admin, monkeypatch)
    before = deepcopy(admin.app.state.auth.store.state)
    for invalid in ([], [one], [one, one], [one, old], [old, one, two]):
        assert (
            admin.patch(url, json=dict(**selection, expected_roles=invalid)).status_code
            == 409
        )
    for malformed in (None, [{**one, "user_ids": []}, two], [one] * 1001):
        assert (
            admin.patch(
                url, json=dict(**selection, expected_roles=malformed)
            ).status_code
            == 422
        )
    assert (
        admin.post(_ACCOUNTS, json={**_ACCOUNT, "expected_roles": None}).status_code
        == 422
    )
    assert (
        admin.patch(url, json={"expected_roles": [old], "disabled": True}).status_code
        == 409
    )
    assert admin.app.state.auth.store.state == before
    assert (
        admin.patch(url, json=dict(**selection, expected_roles=[two, one])).status_code
        == 200
    )
    current = _original(admin, _ACCOUNTS, user)
    assert set(current["role_ids"]) == {retained, first, second}
    assert (
        admin.patch(url, json=dict(expected=current, disabled=True)).status_code == 200
    )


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
    changes = {"name": "Renamed"} if path == _ROLES else {}
    response = _save(admin, path, key, expected, **changes)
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
    # A real edit must still probe even though an unchanged guarded PUT is read-only.
    changes = {"name": "New readers"} if path == _ROLES else {}
    assert _save(admin, path, key, original, **changes).status_code == 409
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
