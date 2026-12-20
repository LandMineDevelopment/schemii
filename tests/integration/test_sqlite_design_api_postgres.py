"""Reopen an offline design through a second API and durable metadata session."""

from schemii.common.auth.service import COOKIE, password_hash
from schemii.common.auth.sessions import _token_hash
from schemii.common.connections.postgres_store import PostgresConnectionRepository
from schemii.common.connections.service import ConnectionService
from schemii.common.metadata.factory import MetadataRepositories
from schemii.main import ApplicationServices, create_app
from schemii.schemii.designs.store import InMemoryDesignRepository
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from tests.integration.test_snapshot_workspaces_postgres import (
    managed as managed,
    upgrade_database as upgrade_database,
)
from tests.test_api import FakePostgresGateway
from tests.test_snapshot_api import _client
from tests.test_snapshot_workspaces import save
from tests.test_sqlite_catalog import _inspect, publish as publish
from tests.test_sqlite_design_api import _EDIT, _MIXED, _hidden


def _offline_api(connect, fixture_profiles: PostgresConnectionRepository):
    # Each app registers its own mutation guard against the same metadata.
    profiles = PostgresConnectionRepository(connect, fixture_profiles._cipher)
    workspaces = PostgresWorkspaceRepository(connect)
    services = ApplicationServices(
        metadata=MetadataRepositories(connections=profiles, connection_factory=connect),
        connections=ConnectionService(profiles, (workspaces,)),
        postgres=FakePostgresGateway(),
        workspaces=workspaces,
        designs=InMemoryDesignRepository(),
    )
    return _client(create_app(services))


def _saved_design(managed, publish, monkeypatch):
    monkeypatch.setenv("SCHEMII_AUTH_ENABLED", "1")
    monkeypatch.delenv("SCHEMII_SETUP_TOKEN_FILE", raising=False)
    connect, profiles, binding = managed
    catalog = _inspect(
        publish(_MIXED, generation=binding.identity.resource.generation),
        check=lambda: binding,
    )
    source = save(
        PostgresWorkspaceRepository(connect),
        binding,
        document=catalog.model_dump_json(),
    )
    with connect() as db:
        db.execute(
            "UPDATE metadata.auth_accounts SET password_hash=%s WHERE user_id='author'",
            (password_hash("fixture-author-password"),),
        )
    api = _offline_api(connect, profiles)
    login = api.post(
        "/api/v1/auth/login",
        json=dict(username="author", password="fixture-author-password"),
    )
    assert login.status_code == 200
    url = f"/api/v1/schemii/snapshot-workspaces/{source.id}/design"
    first = api.get(url)
    assert first.status_code == 200 and not first.json()["saved"]
    update = dict(
        expectedRevision=1, sourceFingerprint=source.fingerprint, edits=[_EDIT]
    )
    result = api.put(url, json=update)
    assert result.status_code == 200, result.text
    saved = result.json()
    assert saved["revision"] == 2 and saved["saved"]
    return api, url, first.json(), update, saved


def test_sqlite_design_http_reopens_on_independent_postgres_metadata(
    managed, publish, monkeypatch
):
    connect, profiles, _ = managed
    api, url, first, update, saved = _saved_design(managed, publish, monkeypatch)
    reopened = _offline_api(connect, profiles)
    reopened.cookies.update(api.cookies)
    assert reopened.get(url).json() == saved
    assert (
        reopened.get(url + "/export.json?expectedRevision=2").json()
        == saved["document"]
    )
    assert _EDIT["sql"] in reopened.get(url + "/export.sql?expectedRevision=2").text
    assert reopened.put(url, json=update).status_code == 409
    original = reopened.get(url.removesuffix("/design")).json()
    assert original["workspace"]["revision"] == 2
    assert original["catalog"]["objects"] == first["document"]["objects"]

    # Product access still exists on another role, separate from the grant.
    with connect() as db:
        db.execute("UPDATE metadata.auth_roles SET capabilities='[]' WHERE id='reader'")
    for response in (
        reopened.get(url),
        reopened.put(url, json={**update, "expectedRevision": 2}),
        api.get(url + "/export.json?expectedRevision=2"),
        api.get(url + "/export.sql?expectedRevision=2"),
    ):
        assert response.status_code == 404
        assert "CREATE TABLE" not in response.text
    assert not api.app.state.services.postgres.connections
    assert not reopened.app.state.services.postgres.connections


def test_logout_in_progress_blocks_only_the_initiating_session(
    managed, publish, monkeypatch
):
    connect, profiles, _ = managed
    api, url, _, update, saved = _saved_design(managed, publish, monkeypatch)
    peer = _offline_api(connect, profiles)
    login = peer.post(
        "/api/v1/auth/login",
        json=dict(username="author", password="fixture-author-password"),
    )
    assert login.status_code == 200
    edit = {
        **_EDIT,
        "sql": "CREATE TABLE notes(id INTEGER PRIMARY KEY, value TEXT, pending INT)",
    }
    update = {**update, "expectedRevision": 2, "edits": [edit]}
    with connect() as blocker:
        # Ordinary session reads still see the pre-delete row. The final
        # check must refuse a pending logout, without waiting on its lock.
        deleted = blocker.execute(
            "DELETE FROM metadata.auth_sessions WHERE token_hash=%s",
            (_token_hash(api.cookies[COOKIE]),),
        )
        assert deleted.rowcount == 1
        response = api.put(url, json=update)
        _hidden(response, 401)
        assert response.json()["error"]["code"] == "snapshot_denied"
        assert peer.get(url).json() == saved
        assert peer.put(url, json=update).json()["revision"] == 3
