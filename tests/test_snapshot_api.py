"""Offline HTTP checks with real snapshot files, account sessions and grants."""

from contextlib import closing, contextmanager
import sqlite3
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from schemii import main
from schemii.common.auth.middleware import default_trusted_origins
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.store import ConnectionLimitError
from schemii.common.sqlite.errors import SnapshotError
from schemii.common.sqlite.reader import SnapshotReadError
from schemii.common.sqlite.snapshots import SnapshotRegistry
from tests.test_account_auth import bootstrap
from tests.test_api import FakePostgresGateway, create_connection
from tests.test_sqlite_snapshots import (
    _DATE,
    _KEY,
    _database,
    _manifest,
    _publish,
    root as root,
)

_ADMIN = "/api/v1/admin/schemii-snapshots"
_AVAILABLE = _ADMIN + "/available"
_MANAGED = "/api/v1/admin/schemii-connections"
_CONNECTIONS = "/api/v1/connections"
_GRANTED = _CONNECTIONS + "/snapshots"
_ROLES = "/api/v1/admin/roles"
_ACCOUNTS = "/api/v1/admin/accounts"
_REFERENCE = {"snapshotId": _KEY, "generation": 1}
_READER = {"username": "reader", "password": "fixture-reader-password"}
_ACCOUNT = {**_READER, "display_name": "Reader"}
_CAPS = ["schemii:access"]
_PG = dict(
    name="Managed",
    host="localhost",
    database="books",
    username="reader",
    password="fixture-pg-password",
)


def _client(app):
    origin = default_trusted_origins().partition(",")[0]
    return TestClient(app, base_url=origin, headers={"Origin": origin})


def _application(monkeypatch, registry, *, authenticated=True):
    # Use the real composition and routers without entering the server lifespan.
    monkeypatch.setenv("SCHEMII_STORAGE_MODE", "memory")
    monkeypatch.setenv("SCHEMII_AUTH_ENABLED", "1" if authenticated else "0")
    monkeypatch.delenv("SCHEMII_SETUP_TOKEN_FILE", raising=False)
    monkeypatch.setenv("SCHEMII_SETUP_TOKEN", "setup-secret")
    monkeypatch.setattr(main, "snapshot_registry_from_environment", lambda: registry)
    monkeypatch.setattr(
        main, "PsycopgPostgresGateway", lambda **kwargs: FakePostgresGateway()
    )
    api = _client(main.create_app())
    if authenticated:
        bootstrap(api)
    return api


@pytest.fixture
def registry(root):
    _publish(root)
    return SnapshotRegistry(root)


@pytest.fixture
def admin(monkeypatch, registry):
    return _application(monkeypatch, registry)


@pytest.fixture
def profile(admin):
    response = admin.post(_ADMIN, json=_REFERENCE)
    assert response.status_code == 201
    return response.json()


def _grant(profile):
    return dict(
        owner_id=SCHEMII_CONNECTION_OWNER_ID,
        connection_id=profile["id"],
        allow_authoring=True,
    )


def _delete(api, profile):
    return api.delete(
        f"{_ADMIN}/{profile['id']}", params={"expectedRevision": profile["revision"]}
    )


def _audit(api):
    with api.app.state.auth.store.transaction() as state:
        return [
            entry
            for entry in state["audit"]
            if entry[1].startswith("schemii_snapshot.")
        ]


def test_admin_inventory_registration_and_removal_preserve_operator_files(
    admin, registry, root
):
    before = {path.name: path.read_bytes() for path in root.iterdir()}
    assert admin.get(_ADMIN).json() == {"snapshots": []}
    available = admin.get(_AVAILABLE)
    assert available.json() == {
        "snapshots": [
            {**_REFERENCE, "label": "Café A", "refreshedAt": _DATE, "mode": "read_only"}
        ]
    }
    result = admin.post(_ADMIN, json=_REFERENCE)
    assert result.status_code == 201
    profile = result.json()
    identifier = profile["id"]
    assert identifier.startswith("sqlite_")
    assert profile == {
        **_REFERENCE,
        "id": identifier,
        "backend": "sqlite",
        "profileVersion": 1,
        "name": "Café A",
        "mode": "read_only",
        "ownership": "schemii",
        "ownerId": SCHEMII_CONNECTION_OWNER_ID,
        "revision": 1,
        "createdAt": profile["createdAt"],
        "updatedAt": profile["updatedAt"],
    }
    assert admin.get(_ADMIN).json() == {"snapshots": [profile]}
    assert admin.get(_MANAGED).json() == {"connections": []}
    assert admin.get("/api/v1/admin/resources").json()["connections"] == []
    assert admin.get(_GRANTED).json() == {"snapshots": []}
    assert admin.post(f"{_CONNECTIONS}/{identifier}/test").status_code == 404
    assert admin.get(f"{_CONNECTIONS}/{identifier}/namespaces").status_code == 404
    probe = admin.post(f"{_MANAGED}/{identifier}/test")
    assert probe.json() == {
        "ok": True,
        "database": "Café A",
        "serverVersion": sqlite3.sqlite_version,
    }
    for response in (available, result, probe):
        assert response.headers["cache-control"] == "no-store"
        assert str(root) not in response.text
        assert registry.fingerprint(_KEY, 1) not in response.text
    assert admin.delete(f"{_ADMIN}/{identifier}").status_code == 422
    conflict = _delete(admin, {**profile, "revision": 2})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["details"] == {"currentRevision": 1}
    assert _delete(admin, profile).status_code == 204
    assert _delete(admin, profile).status_code == 404
    assert admin.get(_ADMIN).json() == {"snapshots": []}
    assert admin.get(_AVAILABLE).json() == available.json()
    assert {path.name: path.read_bytes() for path in root.iterdir()} == before
    actor = admin.get("/api/v1/auth/me").json()["user"]["id"]
    assert _audit(admin) == [
        (actor, f"schemii_snapshot.{action}", identifier)
        for action in ("create", "delete")
    ]
    assert not admin.app.state.services.postgres.connections


def test_registration_rejects_client_metadata_locations_and_stale_generations(
    admin, root
):
    private = "file:" + str(root / "private.db")
    for invalid in (
        {"snapshotId": private},
        {"snapshotId": _KEY.upper()},
        {"snapshotId": None},
        {"generation": True},
        {"generation": "1"},
        {"generation": 0},
        {"generation": 2**63},
        {"generation": 1.0},
        {"label": private},
        {"name": private},
        {"path": private},
        {"uri": private},
        {private: "secret"},
        {"password": private},
        {"sha256": private},
        {"backend": "sqlite"},
        {"mode": "write"},
    ):
        response = admin.post(_ADMIN, json={**_REFERENCE, **invalid})
        assert response.status_code == 422
        assert "private.db" not in response.text
    upload = admin.post(_ADMIN, files={"file": ("private.db", b"content")})
    assert upload.status_code == 422
    assert "private.db" not in upload.text
    stale = admin.post(_ADMIN, json={**_REFERENCE, "generation": 2})
    assert (
        stale.status_code == 409 and stale.json()["error"]["code"] == "snapshot_stale"
    )
    assert admin.get(_ADMIN).json() == {"snapshots": []}
    assert not _audit(admin)


def test_disabled_and_empty_registry_leave_postgres_and_auth_boundaries_intact(
    monkeypatch, root
):
    disabled = _application(monkeypatch, None)
    assert disabled.get(_ADMIN).json() == {"snapshots": []}
    for response in (disabled.get(_AVAILABLE), disabled.post(_ADMIN, json=_REFERENCE)):
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "target_backend_unavailable"
    personal = create_connection(disabled)
    assert disabled.post(f"{_CONNECTIONS}/{personal['id']}/test").status_code == 200
    _manifest(root, [])
    registry = SnapshotRegistry(root)
    empty = _application(monkeypatch, registry)
    assert empty.get(_AVAILABLE).json() == {"snapshots": []}
    assert empty.get(_ADMIN).json() == {"snapshots": []}
    assert _client(empty.app).get(_AVAILABLE).status_code == 401
    local = _application(monkeypatch, registry, authenticated=False)
    assert local.get(_AVAILABLE).status_code == 403
    assert local.post(_ADMIN, json=_REFERENCE).status_code == 403


def test_disabling_registry_preserves_profile_removal_but_blocks_new_grants(
    admin, profile, monkeypatch
):
    metadata = admin.app.state.services.metadata
    monkeypatch.setattr(main, "create_metadata_repositories", lambda **kwargs: metadata)
    disabled = _application(monkeypatch, None)
    assert disabled.get(_ADMIN).json() == {"snapshots": [profile]}
    assert disabled.post(f"{_MANAGED}/{profile['id']}/test").status_code == 503
    role = dict(name="Readers", capabilities=_CAPS, connections=[_grant(profile)])
    assert disabled.post(_ROLES, json=role).status_code == 503
    assert _delete(disabled, profile).status_code == 204
    assert disabled.get(_ADMIN).json() == {"snapshots": []}


@pytest.mark.parametrize("direct", [False, True])
def test_whole_snapshot_grant_revocation_after_retirement_preserves_pg_and_user_data(
    admin,
    profile,
    registry,
    root,
    tmp_path,
    direct,
):
    managed = admin.post(_MANAGED, json=_PG).json()
    access = dict(capabilities=_CAPS, connections=[_grant(managed), _grant(profile)])
    account = admin.post(
        _ACCOUNTS, json={**_ACCOUNT, "direct_access": access if direct else {}}
    ).json()
    if not direct:
        role = dict(name="Readers", user_ids=[account["id"]])
        created = admin.post(_ROLES, json={**role, **access})
        assert created.status_code == 201
        role_url = f"{_ROLES}/{created.json()['id']}"
    reader = _client(admin.app)
    assert reader.post("/api/v1/auth/login", json=_READER).status_code == 200
    personal = create_connection(reader)
    identifier = profile["id"]
    url = f"{_CONNECTIONS}/{identifier}"
    assert reader.get(_GRANTED).json() == {"snapshots": [profile]}
    assert reader.post(url + "/test").json() == {
        "ok": True,
        "database": "Café A",
        "serverVersion": sqlite3.sqlite_version,
    }
    assert reader.get(url + "/namespaces").json() == {
        "connectionId": identifier,
        "connectionRevision": 1,
        "namespaces": [{"name": "main", "system": False}],
    }
    for response in (
        reader.get(_ADMIN),
        reader.get(_AVAILABLE),
        reader.post(_ADMIN, json=_REFERENCE),
        reader.post(f"{_MANAGED}/{identifier}/test"),
        _delete(reader, profile),
    ):
        assert response.status_code == 403
    # Retire the generation offline. Revocation must not need an openable file.
    root.chmod(0o700)
    retired = _database(root).rename(tmp_path / "retired")
    _manifest(root, [])
    registry.refresh()
    assert admin.get(_AVAILABLE).json() == {"snapshots": []}
    assert admin.get(_ADMIN).json() == {"snapshots": [profile]}
    assert admin.post(_ROLES, json=dict(name="Retired", **access)).status_code == 409
    for response in (reader.post(url + "/test"), reader.get(url + "/namespaces")):
        assert response.status_code == 409
        assert "Café A" not in response.text
    blocked = _delete(admin, profile)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"] == {"dependencies": {"account_roles": 1}}
    access["connections"] = [_grant(managed)]
    if direct:
        revoked = admin.patch(
            f"{_ACCOUNTS}/{account['id']}", json={"direct_access": access}
        )
    else:
        revoked = admin.put(role_url, json={**role, **access})
    assert revoked.status_code == 200
    assert reader.get(_GRANTED).json() == {"snapshots": []}
    assert reader.post(url + "/test").status_code == 404
    assert reader.get(url + "/namespaces").status_code == 404
    assert _delete(admin, profile).status_code == 204
    assert retired.is_file()
    assert {item["id"] for item in reader.get(_CONNECTIONS).json()["connections"]} == {
        personal["id"],
        managed["id"],
    }
    assert reader.post(f"{_CONNECTIONS}/{managed['id']}/test").status_code == 200
    assert reader.get(f"{_CONNECTIONS}/{personal['id']}").json() == personal
    assert identifier not in admin.get(_ACCOUNTS).text + admin.get(_ROLES).text


def test_grants_require_the_managed_owner_and_same_role_whole_dataset_access(
    admin, profile
):
    grant = _grant(profile)
    account = admin.post(
        _ACCOUNTS, json={**_ACCOUNT, "direct_access": {"capabilities": _CAPS}}
    ).json()
    account_url = f"{_ACCOUNTS}/{account['id']}"
    dashboard = dict(
        owner_id=account["id"],
        dashboard_id="report",
        connection_id=profile["id"],
        connection_owner_id=SCHEMII_CONNECTION_OWNER_ID,
    )
    for access in (
        dict(capabilities=_CAPS, connections=[{**grant, "owner_id": account["id"]}]),
        dict(capabilities=_CAPS, connections=[{**grant, "allow_authoring": False}]),
        dict(capabilities=_CAPS, connections=[{**grant, "allow_authoring": "true"}]),
        dict(capabilities=_CAPS, connections=[{**grant, "columns": ["name"]}]),
        dict(capabilities=["schemoo:access"], connections=[grant]),
        dict(capabilities=["schemer:access", "schemer:author"], connections=[grant]),
        dict(
            capabilities=["schemer:access", *_CAPS],
            connections=[grant],
            dashboards=[dashboard],
        ),
    ):
        role = dict(name="Invalid grant", user_ids=[account["id"]], **access)
        assert admin.post(_ROLES, json=role).status_code == 422
        assert (
            admin.patch(account_url, json={"direct_access": access}).status_code == 422
        )
    assert profile["id"] not in admin.get(_ROLES).text + admin.get(_ACCOUNTS).text
    assert _delete(admin, profile).status_code == 204


def test_only_schemii_discovery_accepts_a_granted_snapshot(admin, profile):
    identifier = profile["id"]
    actor = admin.get("/api/v1/auth/me").json()["user"]["id"]
    access = dict(
        capabilities=[*_CAPS, "schemoo:access", "schemer:access", "schemer:author"],
        connections=[_grant(profile)],
    )
    assert (
        admin.patch(f"{_ACCOUNTS}/{actor}", json={"direct_access": access}).status_code
        == 200
    )
    assert admin.get(_GRANTED).json() == {"snapshots": [profile]}
    assert admin.get(_CONNECTIONS).json() == {"connections": []}
    assert admin.get(_MANAGED).json() == {"connections": []}
    for product in ("schemoo", "schemer"):
        assert admin.get(_GRANTED, params={"product": product}).status_code == 422
        for response in (
            admin.post(
                f"{_CONNECTIONS}/{identifier}/test", params={"product": product}
            ),
            admin.get(
                f"{_CONNECTIONS}/{identifier}/namespaces", params={"product": product}
            ),
        ):
            assert response.status_code in (403, 404)
            assert "Café A" not in response.text
    for base in (_MANAGED, _CONNECTIONS):
        url = f"{base}/{identifier}"
        assert admin.get(url).status_code == 404
        assert (
            admin.patch(
                url, json={"expectedRevision": 1, "name": "Changed"}
            ).status_code
            == 404
        )
        assert admin.delete(url, params={"expectedRevision": 1}).status_code == 404
        assert admin.post(base, json={**_PG, **_REFERENCE}).status_code == 422
    assert admin.get(f"{_CONNECTIONS}/{identifier}/deletion-impact").status_code == 404
    target = {"connectionId": identifier, "namespace": "main"}
    assert (
        admin.post("/api/v1/schemii/workspaces/postgres", json=target).status_code
        == 422
    )
    assert (
        admin.post(
            "/api/v1/schemoo/models", json={**target, "name": "Invalid"}
        ).status_code
        == 422
    )
    ai = dict(
        userId=actor,
        product="schemii",
        connectionId=identifier,
        connectionOwnerId=profile["ownerId"],
    )
    assert admin.put("/api/v1/admin/ai/zen/grants", json=ai).status_code == 422
    assert not admin.app.state.services.postgres.connections
    assert admin.get(_ADMIN).json() == {"snapshots": [profile]}


def test_guard_covers_validation_through_direct_and_role_commit_only_for_snapshots(
    admin,
    profile,
    monkeypatch,
):
    service = admin.app.state.services.connections
    auth = admin.app.state.auth
    guard = service.snapshot_grant_guard
    check = service.check_managed_operation
    transaction = auth.store.transaction
    events = []

    @contextmanager
    def observed_guard(**options):
        with guard(**options) as budget:
            events.append("enter")
            yield budget
            events.append("release")

    def observed_check(*args, **options):
        events.append("validate")
        return check(*args, **options)

    @contextmanager
    def observed_transaction(write=False):
        with transaction(write=write) as state:
            yield state
        if write:
            events.append("commit")

    monkeypatch.setattr(service, "snapshot_grant_guard", observed_guard)
    monkeypatch.setattr(service, "check_managed_operation", observed_check)
    monkeypatch.setattr(auth.store, "transaction", observed_transaction)
    access = dict(capabilities=_CAPS, connections=[_grant(profile)])
    account = admin.post(_ACCOUNTS, json={**_ACCOUNT, "direct_access": access})
    assert account.status_code == 201
    url = f"{_ACCOUNTS}/{account.json()['id']}"
    assert admin.patch(url, json={"direct_access": access}).status_code == 200
    role = dict(name="Readers", **access)
    created = admin.post(_ROLES, json=role)
    assert created.status_code == 201
    assert admin.put(f"{_ROLES}/{created.json()['id']}", json=role).status_code == 200
    assert events == ["enter", "validate", "commit", "release"] * 4

    managed = admin.post(_MANAGED, json=_PG).json()
    events.clear()
    access["connections"] = [_grant(managed)]
    assert admin.patch(url, json={"direct_access": access}).status_code == 200
    assert events == ["validate", "commit"]


def test_busy_guard_rejects_snapshot_writes_but_leaves_postgres_available(
    admin, profile
):
    service = admin.app.state.services.connections
    role = dict(name="Readers", capabilities=_CAPS, connections=[_grant(profile)])
    with service.snapshot_grant_guard():
        # TestClient dispatches the synchronous handlers on other worker threads.
        for response in (admin.post(_ROLES, json=role), _delete(admin, profile)):
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "snapshot_busy"
            assert response.json()["error"]["retryable"]
        assert profile["id"] not in admin.get(_ROLES).text
        managed = admin.post(_MANAGED, json=_PG).json()
        access = dict(capabilities=_CAPS, connections=[_grant(managed)])
        assert (
            admin.post(
                _ACCOUNTS, json={**_ACCOUNT, "direct_access": access}
            ).status_code
            == 201
        )
    assert admin.post(_ROLES, json=role).status_code == 201


def test_busy_probe_blocks_grant_writes_and_recovers_after_unlock(monkeypatch, root):
    _publish(root)
    path = _database(root)
    # Keep a descriptor opened before the operator seals this disposable file.
    path.chmod(0o600)
    with closing(sqlite3.connect(path, timeout=0)) as writer:
        path.chmod(0o440)
        admin = _application(monkeypatch, SnapshotRegistry(root))
        profile = admin.post(_ADMIN, json=_REFERENCE).json()
        access = dict(capabilities=_CAPS, connections=[_grant(profile)])
        role = dict(name="Readers", **access)
        writer.execute("BEGIN EXCLUSIVE")
        for response in (
            admin.post(_ROLES, json=role),
            admin.post(_ACCOUNTS, json={**_ACCOUNT, "direct_access": access}),
            admin.post(f"{_MANAGED}/{profile['id']}/test"),
        ):
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "snapshot_busy"
            assert response.json()["error"]["retryable"]
            assert str(path) not in response.text
        assert profile["id"] not in admin.get(_ROLES).text
        assert _READER["username"] not in admin.get(_ACCOUNTS).text
        writer.rollback()
    assert admin.post(_ROLES, json=role).status_code == 201


def test_sanitized_inventory_capacity_and_read_errors(admin, profile, monkeypatch):
    service = admin.app.state.services.connections
    monkeypatch.setattr(
        service, "register_snapshot", Mock(side_effect=ConnectionLimitError(1))
    )
    full = admin.post(_ADMIN, json=_REFERENCE)
    assert (
        full.status_code == 409
        and full.json()["error"]["code"] == "connection_limit_reached"
    )
    for code, expected in (
        ("sqlite_unavailable", 503),
        ("snapshot_unavailable", 503),
        ("snapshot_busy", 503),
        ("snapshot_invalid", 422),
        ("snapshot_limit", 422),
        ("snapshot_denied", 403),
        ("snapshot_cancelled", 409),
        ("snapshot_timeout", 504),
    ):
        if code in {"snapshot_denied", "snapshot_cancelled", "snapshot_timeout"}:
            error = SnapshotReadError(code)
            method = "use_managed_test"
        else:
            error = SnapshotError(code)
            method = "list_available_snapshots"
        error.args = ("private driver detail /private/manifest.json",)
        monkeypatch.setattr(service, method, Mock(side_effect=error))
        response = (
            admin.post(f"{_MANAGED}/{profile['id']}/test")
            if method == "use_managed_test"
            else admin.get(_AVAILABLE)
        )
        assert response.status_code == expected
        assert response.json()["error"]["code"] == code
        assert response.json()["error"]["retryable"] is (
            code in {"snapshot_busy", "snapshot_timeout"}
        )
        assert "private" not in response.text
    assert len(_audit(admin)) == 1
