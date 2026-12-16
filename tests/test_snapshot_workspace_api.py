"""HTTP boundary for personal, immutable catalogs with real SQLite and account grants."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import pytest

from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.sqlite import reader
from schemii.common.sqlite.catalog import SQLiteCatalog
from schemii.common.sqlite.snapshots import SnapshotRegistry
from schemii.schemii.workspaces import snapshot_routes
from schemii.schemii.workspaces.postgres_store import PostgresWorkspaceRepository
from schemii.schemii.workspaces.snapshot_service import SnapshotWorkspaceService
from tests.test_snapshot_api import (
    _ACCOUNT,
    _ACCOUNTS,
    _ADMIN,
    _CAPS,
    _READER,
    _application,
    _client,
    _grant,
)
from tests.test_sqlite_catalog import _MIXED
from tests.test_sqlite_snapshots import (
    _DATE,
    _KEY,
    _database,
    _manifest,
    _publish,
    root as root,
)
from tests.test_workspace_import_transactions import (
    NOW,
    _MetadataConnection,
    _MetadataCursor,
    _MetadataState,
)


_URL = "/api/v1/schemii/snapshot-workspaces"
_PG = "/api/v1/schemii/workspaces"
_GENERATION = 2**63 - 2
_PRIVATE_ROW = "never-return-a-data-row"
_POSITION = {"name": "kid's.table", "x": 3.5, "y": -5}
_LAYOUT = {"expectedRevision": 1, "tables": [_POSITION]}


@pytest.fixture
def registry(root):
    path = _database(root, _GENERATION)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(_MIXED + "CREATE VIEW unresolved AS SELECT * FROM missing;")
        db.execute("INSERT INTO loose (id) VALUES (?)", (_PRIVATE_ROW,))
        db.commit()
    path.chmod(0o440)
    _manifest(
        root,
        [
            dict(
                snapshot_id=_KEY,
                generation=_GENERATION,
                label="Personal catalog",
                refreshed_at=_DATE,
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        ],
    )
    yield SnapshotRegistry(root)
    assert not reader._actors and not reader._resources


@pytest.fixture
def admin(monkeypatch, registry):
    return _application(monkeypatch, registry)


@pytest.fixture
def profile(admin):
    response = admin.post(_ADMIN, json={"snapshotId": _KEY, "generation": _GENERATION})
    assert response.status_code == 201
    return response.json()


def _access(profile):
    return {"direct_access": {"capabilities": _CAPS, "connections": [_grant(profile)]}}


@pytest.fixture
def api(admin, profile):
    created = admin.post(_ACCOUNTS, json={**_ACCOUNT, **_access(profile)})
    assert created.status_code == 201
    client = _client(admin.app)
    assert client.post("/api/v1/auth/login", json=_READER).status_code == 200
    return client


def _actor(api):
    return api.get("/api/v1/auth/me").json()["user"]["id"]


def _reference(profile):
    return dict(
        connectionId=profile["id"],
        expectedConnectionRevision=profile["revision"],
        generation=str(profile["generation"]),
    )


def _open(api, profile):
    result = api.post(_URL, json=_reference(profile))
    assert result.status_code == 200, result.text
    return result.json()


def _url(document):
    return _URL + "/" + document["workspace"]["id"]


def _compare(api, document):
    response = api.get(_url(document) + "/comparison")
    assert response.status_code == 200
    return response.json()


def _revoke(api):
    with api.app.state.auth.store.transaction(write=True) as state:
        for role in state["roles"].values():
            role["connections"] = []


def _undisclosed(response, profile):
    for value in (
        _KEY,
        profile["id"],
        profile["name"],
        POOL,
        _PRIVATE_ROW,
        "kid's.table",
        "never execute",
        "CREATE TABLE",
        "fingerprint",
    ):
        assert value not in response.text


def test_native_document_open_reopen_layout_and_private_binding(
    api, profile, root, registry
):
    actor = _actor(api)
    store = api.app.state.services.workspaces
    picker = dict(
        id=profile["id"], name=profile["name"], revision=1, generation=str(_GENERATION)
    )
    index = api.get(_URL)
    assert index.json() == {"enabled": True, "profiles": [picker], "workspaces": []}
    first = api.post(_URL, json=_reference(profile))
    assert first.status_code == 200, first.text
    document = first.json()
    summary = document["workspace"]
    url = _url(document)
    fingerprint = document["catalog"]["fingerprint"]
    assert summary == dict(
        id=summary["id"],
        revision=1,
        name=profile["name"],
        connectionId=profile["id"],
        connectionRevision=1,
        generation=str(_GENERATION),
        fingerprint=fingerprint,
        updatedAt=summary["updatedAt"],
        access="granted",
    )
    assert summary["id"].startswith("sw_")
    assert (
        set(document) == {"workspace", "tables", "catalog"} and not document["tables"]
    )
    saved = store._snapshots[actor][summary["id"]]
    catalog = SQLiteCatalog.model_validate_json(saved.catalog_json)
    assert saved.binding.identity == catalog.identity
    assert saved.fingerprint == fingerprint == catalog.fingerprint
    assert catalog.identity.resource.parts == (_KEY,)
    assert catalog.identity.resource.generation == _GENERATION
    assert document["catalog"] == catalog.model_dump(mode="json", exclude={"identity"})
    objects = {
        (obj["kind"], obj["name"]): obj for obj in document["catalog"]["objects"]
    }
    child = objects["table", "kid's.table"]
    assert child["foreign_keys"][0]["source_columns"] == ["b", "a"]
    assert child["columns"][-1]["hidden"] == 3
    assert objects["table", '親."Parent']["without_rowid"]
    assert "index_expression_in_sql" in objects["index", "idx'\"危.險"]["warnings"]
    assert (
        "never execute this;  keep  spaces" in objects["trigger", "kid's.table"]["sql"]
    )
    assert objects["view", "unresolved"]["columns"] is None
    assert "view_columns_unavailable" in document["catalog"]["warnings"]
    assert all(obj["protected"] for obj in objects.values())
    assert _compare(api, document) == dict(
        state="current", savedFingerprint=fingerprint, liveFingerprint=fingerprint
    )
    assert api.get(_URL).json()["workspaces"] == [summary]
    for answer in (first, index, api.get(url), api.get(url + "/comparison")):
        assert answer.headers["cache-control"] == "no-store"
        for private in (
            str(root),
            actor,
            POOL,
            _KEY,
            registry.fingerprint(_KEY, _GENERATION),
            "sha256",
            "identity",
            _PRIVATE_ROW,
        ):
            assert private not in answer.text
    changed = api.put(url + "/layout", json=_LAYOUT)
    assert changed.status_code == 200, changed.text
    updated = changed.json()
    assert updated["tables"] == [_POSITION]
    assert updated["workspace"]["revision"] == 2
    assert updated["catalog"] == document["catalog"]
    assert api.get(url).json() == _open(api, profile) == updated
    assert len(store.list_snapshots(actor)) == 1 and not store.list(actor)
    for stale in (
        api.put(url + "/layout", json=_LAYOUT),
        api.delete(url + "?expectedRevision=1"),
    ):
        assert stale.status_code == 409
        assert stale.json()["error"]["details"] == {"currentRevision": 2}
    assert not api.app.state.services.postgres.connections
    assert api.delete(url + "?expectedRevision=2").status_code == 204
    assert api.get(url).status_code == 404


def test_direct_pg_workflows_cannot_use_a_snapshot(api, profile, registry, monkeypatch):
    saved = _open(api, profile)
    identifier = saved["workspace"]["id"]
    url = _PG + "/" + identifier
    for method in ("fingerprint", "open_readonly"):
        monkeypatch.setattr(registry, method, Mock(side_effect=AssertionError))
    assert (
        api.post(
            _PG + "/postgres", json=dict(connectionId=profile["id"], namespace="main")
        ).status_code
        == 422
    )
    for result in (
        api.get(url),
        api.get(url + "/catalog"),
        api.get(url + "/design"),
        api.get(url + "/relations"),
        api.post(
            url + "/migration-plans",
            json=dict(expectedWorkspaceRevision=1, expectedDesignRevision=0),
        ),
        api.post(
            "/api/v1/schemii/migration-plans/" + identifier + "/executions",
            json=dict(reviewDigest="a" * 64),
        ),
        api.post(
            url + "/console/executions",
            json=dict(
                consoleId="con_" + "b" * 32,
                expectedWorkspaceRevision=1,
                expectedSettingsRevision=1,
                mode="managed_read",
                statements=["SELECT 1"],
            ),
        ),
    ):
        assert result.status_code in {403, 404}, (result.url, result.text)
        _undisclosed(result, profile)
    assert not api.app.state.services.postgres.connections
    registry.open_readonly.assert_not_called()
    registry.fingerprint.assert_not_called()


def test_direct_ai_chat_denies_a_snapshot_workspace(
    api, profile, registry, monkeypatch
):
    identifier = _open(api, profile)["workspace"]["id"]
    service = api.app.state.ai_service
    monkeypatch.setattr(
        service, "_require_available_model", Mock(side_effect=AssertionError)
    )
    monkeypatch.setattr(registry, "open_readonly", Mock(side_effect=AssertionError))
    for unavailable in (identifier, "ws_" + "0" * 32):
        response = api.post(
            f"{_PG}/{unavailable}/ai/chats",
            json=dict(providerId="fixture", modelId="fixture"),
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "workspace_not_found"
        assert response.json()["error"]["message"] == "Schemii workspace was not found"
        _undisclosed(response, profile)
    registry.open_readonly.assert_not_called()
    service._require_available_model.assert_not_called()
    assert not api.app.state.services.postgres.connections
    assert not api.get("/api/v1/schemii/ai/chats").json()["chats"]


def test_only_exact_reference_and_positions_accepted(
    api, profile, root, registry, monkeypatch
):
    original = _open(api, profile)
    url = _url(original)
    private = str(root / "private.db")
    monkeypatch.setattr(registry, "open_readonly", Mock(side_effect=AssertionError))
    for invalid in (
        *(
            {"generation": value}
            for value in [
                True,
                1,
                _GENERATION,
                "0",
                "-1",
                "+1",
                "01",
                "1.0",
                " 1",
                "1\n",
                str(2**63),
            ]
        ),
        *({"expectedConnectionRevision": value} for value in [True, 0, "1", 2**53]),
        {"connectionId": "pg_" + "a" * 32},
        {"connectionId": private},
        {private: private},
        {"name": private},
        {"password": private},
        {"path": private},
        {"sql": private},
        {"identity": {}},
        {"catalog": original["catalog"]},
        {"namespace": "main"},
    ):
        response = api.post(_URL, json={**_reference(profile), **invalid})
        assert response.status_code == 422
        assert "private.db" not in response.text
    for key, value in (("expectedConnectionRevision", 2), ("generation", "1")):
        response = api.post(_URL, json={**_reference(profile), key: value})
        assert response.status_code == 409
        _undisclosed(response, profile)
    for invalid in (
        {"expectedRevision": True},
        {"expectedRevision": 2**53},
        {"tables": [_POSITION, _POSITION]},
        {"tables": [{**_POSITION, private: "private"}]},
        {"tables": [{**_POSITION, "name": "missing"}]},
        {"tables": [{**_POSITION, "x": "7"}]},
        {"catalog": original["catalog"]},
        {private: private},
    ):
        response = api.put(url + "/layout", json={**_LAYOUT, **invalid})
        assert response.status_code == 422, response.text
        assert "private.db" not in response.text
    for query in ("", "?expectedRevision=0", "?expectedRevision=" + str(2**53)):
        assert api.delete(url + query).status_code == 422
    assert api.get(url).json() == original
    registry.open_readonly.assert_not_called()


def test_owner_isolation_and_revocation_allow_only_explicit_owner_removal(
    admin, api, profile
):
    assert _client(admin.app).get(_URL).status_code == 401
    assert admin.get(_URL).json() == dict(enabled=True, profiles=[], workspaces=[])
    assert admin.post(_URL, json=_reference(profile)).status_code == 404
    original = _open(api, profile)
    url = _url(original)
    admin_id = _actor(admin)
    assert (
        admin.patch(f"{_ACCOUNTS}/{admin_id}", json=_access(profile)).status_code == 200
    )
    other = _open(admin, profile)
    assert other["catalog"] == original["catalog"] and _url(other) != url
    for response in (
        admin.get(url),
        admin.get(url + "/comparison"),
        admin.put(url + "/layout", json=_LAYOUT),
        admin.delete(url + "?expectedRevision=1"),
    ):
        assert response.status_code == 404
        _undisclosed(response, profile)
    revoked = admin.patch(
        f"{_ACCOUNTS}/{_actor(api)}", json={"direct_access": {"capabilities": _CAPS}}
    )
    assert revoked.status_code == 200
    assert api.get(_URL).json() == dict(
        enabled=True,
        profiles=[],
        workspaces=[
            {"id": original["workspace"]["id"], "revision": 1, "access": "revoked"}
        ],
    )
    for response in (
        api.get(url),
        api.get(url + "/comparison"),
        api.put(url + "/layout", json=_LAYOUT),
        api.post(_URL, json=_reference(profile)),
    ):
        assert response.status_code in (403, 404)
        _undisclosed(response, profile)
    assert api.delete(url + "?expectedRevision=2").status_code == 409
    assert api.delete(url + "?expectedRevision=1").status_code == 204
    assert api.get(_URL).json()["workspaces"] == []
    assert admin.get(_url(other)).json() == other


def test_disabled_and_replaced_generation_preserve_authorized_saved_work(
    api, admin, profile, registry, root, tmp_path, monkeypatch
):
    original = _open(api, profile)
    url = _url(original)
    fingerprint = original["catalog"]["fingerprint"]
    service = api.app.state.services.connections
    with monkeypatch.context() as disabled:
        disabled.setattr(service, "_snapshot_registry", None)
        disabled.setattr(service, "_snapshot_reader", None)
        disabled.setattr(registry, "fingerprint", Mock(side_effect=AssertionError))
        disabled.setattr(registry, "open_readonly", Mock(side_effect=AssertionError))
        assert api.get(_URL).json() == dict(
            enabled=False, profiles=[], workspaces=[original["workspace"]]
        )
        assert api.get(url).json() == original
        assert _compare(api, original) == dict(
            state="unavailable", savedFingerprint=fingerprint
        )
        assert api.post(_URL, json=_reference(profile)).status_code == 503
        saved = api.put(url + "/layout", json=_LAYOUT)
        assert saved.status_code == 200 and saved.json()["tables"] == [_POSITION]
    root.chmod(0o700)
    _database(root, _GENERATION).rename(tmp_path / "retired")
    _publish(root, "replacement", _GENERATION + 1)
    registry.refresh()
    assert api.get(_URL).json()["profiles"] == []
    assert api.post(_URL, json=_reference(profile)).status_code == 409
    assert _compare(api, original) == dict(
        state="retired", savedFingerprint=fingerprint
    )
    assert api.get(url).json() == saved.json()
    replacement = admin.post(
        _ADMIN, json=dict(snapshotId=_KEY, generation=_GENERATION + 1)
    ).json()
    grants = {
        "direct_access": {"capabilities": _CAPS, "connections": [_grant(replacement)]}
    }
    # The old profile remains linked to its own saved workspace, never the replacement.
    assert admin.patch(f"{_ACCOUNTS}/{_actor(api)}", json=grants).status_code == 200
    assert api.get(url).status_code == 404
    second = _open(api, replacement)
    assert _url(second) != url and second["catalog"]["fingerprint"] != fingerprint
    assert second["workspace"]["generation"] == str(2**63 - 1)


def test_verify_saved_and_live_catalog_before_replay_or_save(api, profile, monkeypatch):
    original = _open(api, profile)
    url = _url(original)
    store = api.app.state.services.workspaces
    rows = store._snapshots[_actor(api)]
    saved = rows[original["workspace"]["id"]]
    for field in ("sql", "identity", "fingerprint"):
        bad = json.loads(saved.catalog_json)
        if field == "sql":
            bad["objects"][0]["sql"] = "private native detail"
        elif field == "identity":
            bad["identity"]["resource"]["generation"] -= 1
        else:
            bad["fingerprint"] = "0" * 64
        rows[saved.id] = replace(saved, catalog_json=json.dumps(bad))
        for result in (
            api.get(url),
            api.get(url + "/comparison"),
            api.put(url + "/layout", json=_LAYOUT),
        ):
            assert result.status_code == 503
            assert "private native detail" not in result.text
            _undisclosed(result, profile)
        assert rows[saved.id].revision == 1
    rows[saved.id] = saved
    catalog = SQLiteCatalog.model_validate_json(saved.catalog_json)
    service = api.app.state.services.connections
    native = service._snapshot_reader
    create = Mock(side_effect=AssertionError)
    monkeypatch.setattr(store, "create_snapshot", create)
    for change, status in (
        ({"identity": replace(catalog.identity, revision=2)}, 409),
        ({"warnings": ("private native detail",)}, 503),
    ):
        monkeypatch.setattr(
            native,
            "inspect_catalog",
            Mock(return_value=catalog.model_copy(update=change)),
        )
        response = api.post(_URL, json=_reference(profile))
        assert response.status_code == status
        assert "private native detail" not in response.text
        _undisclosed(response, profile)
    create.assert_not_called()


def test_comparison_uses_a_fresh_native_fingerprint_without_retargeting(api, profile):
    original = _open(api, profile)
    store = api.app.state.services.workspaces
    saved = store._snapshots[_actor(api)][original["workspace"]["id"]]
    # A valid earlier inspection with different coverage, on the same grant.
    earlier = SQLiteCatalog(identity=saved.binding.identity, objects=(), warnings=())
    store._snapshots[_actor(api)][saved.id] = replace(
        saved, catalog_json=earlier.model_dump_json(), fingerprint=earlier.fingerprint
    )
    assert _compare(api, original) == {
        "state": "changed",
        "savedFingerprint": earlier.fingerprint,
        "liveFingerprint": original["catalog"]["fingerprint"],
    }
    assert api.get(_url(original)).json()["catalog"]["objects"] == []
    assert _url(_open(api, profile)) != _url(original)


def test_live_contention_and_last_digest_withhold_delivery(
    api, profile, registry, monkeypatch
):
    connections = api.app.state.services.connections
    store = api.app.state.services.workspaces
    original = _open(api, profile)
    with connections._lock_for(POOL, profile["id"]):
        busy = api.post(_URL, json=_reference(profile))
        assert busy.status_code == 503
        assert busy.json()["error"]["code"] == "snapshot_busy"
        assert busy.json()["error"]["retryable"]
        _undisclosed(busy, profile)
        assert _compare(api, original) == dict(
            state="unavailable", savedFingerprint=original["catalog"]["fingerprint"]
        )
    create = store.create_snapshot

    def replaced_after_save(*args, **kwargs):
        result = create(*args, **kwargs)
        monkeypatch.setattr(registry, "fingerprint", Mock(return_value="f" * 64))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store, "create_snapshot", replaced_after_save)
        withheld = api.post(_URL, json=_reference(profile))
        assert withheld.status_code == 409
        _undisclosed(withheld, profile)
        registry.fingerprint.assert_called_once()
    assert api.get(_url(original)).json() == original


def test_waiting_on_store_rechecks_access_before_saving(api, profile, monkeypatch):
    store = api.app.state.services.workspaces
    entered = Event()
    create = store.create_snapshot

    def waiting(*args, **kwargs):
        entered.set()
        return create(*args, **kwargs)

    monkeypatch.setattr(store, "create_snapshot", waiting)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with store._lock:
            job = pool.submit(api.post, _URL, json=_reference(profile))
            assert entered.wait(5) and not job.done()
            _revoke(api)
        result = job.result(timeout=5)
    assert result.status_code == 404
    _undisclosed(result, profile)
    assert not store.list_snapshots(_actor(api))


def test_expired_open_does_not_publish_in_memory_after_quota_check(
    api, profile, monkeypatch
):
    store = api.app.state.services.workspaces
    capacity = store._check_workspace_capacity
    now = monotonic()

    def expire(owner):
        nonlocal now
        capacity(owner)
        now += reader._LIFETIME_SECONDS

    with monkeypatch.context() as patch:
        patch.setattr(reader, "monotonic", lambda: now)
        patch.setattr(store, "_check_workspace_capacity", expire)
        response = api.post(_URL, json=_reference(profile))
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "snapshot_timeout"
    _undisclosed(response, profile)
    assert not store.list_snapshots(_actor(api))
    assert _open(api, profile)["workspace"]["revision"] == 1


_SAVE_STAGES = [
    "checkout",
    "profile",
    "owner",
    "workspace",
    "grant",
    "capacity",
    "insert",
    "exit",
]


@pytest.mark.parametrize("stop", _SAVE_STAGES)
@pytest.mark.parametrize("timeout", [False, True], ids=["cancel", "deadline"])
def test_interrupted_open_rolls_back_at_metadata_waits(
    api, profile, monkeypatch, stop, timeout
):
    actor = _actor(api)
    services = api.app.state.services
    budget = reader.ReadBudget.start()
    events = []

    def reached(stage):
        events.append(stage)
        if stage == stop:
            if timeout:
                monkeypatch.setattr(reader, "monotonic", lambda: budget.deadline)
            else:
                budget.cancel.cancel()

    class Cursor(_MetadataCursor):
        def execute(self, query, parameters=()):
            super().execute(query, parameters)
            sql = self.connection.statements[-1]
            if "FROM metadata.postgres_connections" in sql:
                assert "FOR SHARE" in sql and profile["id"] in parameters
                reached("profile")
            elif "FROM metadata.users" in sql:
                assert "FOR UPDATE" in sql and parameters == (actor,)
                reached("owner")
            elif "AS workspace_count" in sql:
                reached("capacity")
            elif "FROM schemii.snapshot_workspaces" in sql:
                assert "FOR SHARE" in sql and parameters[0] == actor
                reached("workspace")
            elif "FROM metadata.auth_role_connections" in sql:
                assert "FOR SHARE OF a, r, ur, g" in sql
                assert parameters == (actor, POOL, "schemii:access", profile["id"])
                self._row = {"role_id": "reader"}
                reached("grant")
            elif "INSERT INTO schemii.snapshot_workspaces" in sql:
                self.connection.state.pending.append("snapshot")
                self._row = dict(created_at=NOW, updated_at=NOW, revision=1)
                reached("insert")

        def __exit__(self, *args):
            reached("exit")
            super().__exit__(*args)

    db = _MetadataConnection(_MetadataState())
    db.cursor_instance = Cursor(db)

    def checkout():
        assert not events
        reached("checkout")
        return db

    writer = PostgresWorkspaceRepository(checkout)
    access = services.connections.for_product("schemii")
    lookup = access.snapshot_workspace_profile

    def profile_check(*args, **kwargs):
        assert not events or db.closed
        return lookup(*args, **kwargs)

    monkeypatch.setattr(access, "snapshot_workspace_profile", profile_check)
    service = SnapshotWorkspaceService(actor, writer, access, services.postgres)
    with pytest.raises(reader.SnapshotReadError) as caught:
        service.open(profile["id"], profile["revision"], _GENERATION, budget)
    assert caught.value.code == (
        "snapshot_timeout" if timeout else "snapshot_cancelled"
    )
    assert db.closed and db.rollbacks == 1 and db.commits == 0
    assert not db.state.pending and not db.state.durable
    assert events[-1] == "exit"
    assert events[:-1] == _SAVE_STAGES[:-1][: _SAVE_STAGES.index(stop) + 1]


@pytest.mark.parametrize(
    "stage", ["open", "reopen", "layout", "comparison", "inventory"]
)
def test_grant_revocation_during_delivery_never_returns_metadata(
    api, profile, registry, monkeypatch, stage
):
    original = _open(api, profile)
    url = _url(original)
    store = api.app.state.services.workspaces
    if stage == "inventory":
        listing = registry.list_snapshots

        def revoked():
            result = listing()
            _revoke(api)
            return result

        monkeypatch.setattr(registry, "list_snapshots", revoked)
        assert api.get(_URL).json() == dict(
            enabled=True,
            profiles=[],
            workspaces=[
                {"id": original["workspace"]["id"], "revision": 1, "access": "revoked"}
            ],
        )
        return
    if stage == "comparison":

        def unavailable(*args, **kwargs):
            _revoke(api)
            raise reader.SnapshotReadError("snapshot_busy")

        monkeypatch.setattr(registry, "open_readonly", unavailable)
        response = api.get(url + "/comparison")
    else:
        method = {
            "open": "create_snapshot",
            "reopen": "get_snapshot",
            "layout": "update_snapshot_layout",
        }[stage]
        deliver = getattr(store, method)

        def revoke_after(*args, **kwargs):
            result = deliver(*args, **kwargs)
            _revoke(api)
            return result

        monkeypatch.setattr(store, method, revoke_after)
        if stage == "open":
            response = api.post(_URL, json=_reference(profile))
        elif stage == "reopen":
            response = api.get(url)
        else:
            response = api.put(url + "/layout", json=_LAYOUT)
    assert response.status_code == 404
    _undisclosed(response, profile)


def test_one_live_budget_and_no_delivery_after_timeout(
    api, profile, registry, monkeypatch
):
    started = now = monotonic()
    deadlines = []
    signals = []
    original = registry.fingerprint

    def fingerprint(*args, **kwargs):
        deadlines.append(kwargs["deadline"])
        signals.append(kwargs["check"].__self__.cancel)
        return original(*args, **kwargs)

    monkeypatch.setattr(registry, "fingerprint", fingerprint)
    native = api.app.state.services.connections._snapshot_reader
    inspect = native.inspect_catalog

    def inspect_catalog(*args, **kwargs):
        deadlines.append(kwargs["deadline"])
        signals.append(kwargs["cancel"])
        return inspect(*args, **kwargs)

    monkeypatch.setattr(native, "inspect_catalog", inspect_catalog)
    monkeypatch.setattr(reader, "monotonic", lambda: now)
    store = api.app.state.services.workspaces
    create = store.create_snapshot

    def late(*args, **kwargs):
        nonlocal now
        result = create(*args, **kwargs)
        now += reader._LIFETIME_SECONDS
        return result

    monkeypatch.setattr(store, "create_snapshot", late)
    result = api.post(_URL, json=_reference(profile))
    assert result.status_code == 504
    assert result.json()["error"]["code"] == "snapshot_timeout"
    _undisclosed(result, profile)
    assert len(deadlines) >= 3 and set(deadlines) == {
        started + reader._LIFETIME_SECONDS
    }
    assert len(set(signals)) == 1


def test_disconnect_joins_the_reader_and_releases_admission(api, profile, monkeypatch):
    inspecting = Event()
    closed = Event()
    run_live = snapshot_routes._live
    original = reader._inspect

    def wait_for_cancel(*args):
        inspecting.set()
        assert signal._connection is not None
        assert signal._stopped.wait(5)
        return original(*args)

    async def receive():
        assert await anyio.to_thread.run_sync(inspecting.wait, 5)
        return {"type": "http.disconnect"}

    async def client_gone(request, work):
        def worker(budget):
            nonlocal signal
            signal = budget.cancel
            try:
                return work(budget)
            finally:
                closed.set()

        return await run_live(SimpleNamespace(receive=receive), worker)

    signal = None
    with monkeypatch.context() as patch:
        patch.setattr(snapshot_routes, "_live", client_gone)
        patch.setattr(reader, "_inspect", wait_for_cancel)
        response = api.post(_URL, json=_reference(profile))
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "snapshot_cancelled"
        assert closed.is_set() and signal._connection is None
        assert not reader._actors and not reader._resources
        assert not api.get(_URL).json()["workspaces"]
    assert _open(api, profile)["workspace"]["revision"] == 1


def test_native_error_is_redacted_and_access_is_checked_before_read(
    api, profile, root, monkeypatch
):
    def invalid(*args):
        raise sqlite3.OperationalError(f"private error in {root}, password=private")

    with monkeypatch.context() as patch:
        patch.setattr(reader, "_inspect", invalid)
        response = api.post(_URL, json=_reference(profile))
        assert response.status_code == 403
        assert "private" not in response.text and str(root) not in response.text
        _undisclosed(response, profile)
    actor = _actor(api)
    with api.app.state.auth.store.transaction(write=True) as state:
        for role in state["roles"].values():
            if actor in role["user_ids"] and role["connections"]:
                role["capabilities"].remove("schemii:access")
        state["roles"]["separate"] = dict(
            id="separate",
            name="separate",
            user_ids=[actor],
            capabilities=_CAPS,
            connections=[],
            dashboards=[],
        )
    assert api.get(_URL).json() == dict(enabled=True, profiles=[], workspaces=[])
    monkeypatch.setattr(reader, "_inspect", Mock(side_effect=AssertionError))
    assert api.post(_URL, json=_reference(profile)).status_code == 404
    reader._inspect.assert_not_called()


def test_default_postgres_application_works_without_sqlite3(tmp_path):
    # Cold import so previously loaded modules cannot mask an eager SQLite dependency.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
sys.modules["sqlite3"] = None
from tests.test_api import client, create_connection, create_workspace
api, gateway = client()
assert api.get("/api/v1/schemii/snapshot-workspaces").status_code == 403
profile = create_connection(api)
workspace = create_workspace(api, profile["id"])
assert workspace["connectionId"] == profile["id"]
assert gateway.connections
assert sys.modules["sqlite3"] is None
""",
        ],
        check=True,
        env={
            "PATH": os.environ["PATH"],
            "TMPDIR": str(tmp_path),
            "PYTHONPATH": "src:.",
            "PYTHONDONTWRITEBYTECODE": "1",
            "SCHEMII_DEPLOYMENT_MODE": "local-development",
            "SCHEMII_TARGET_EGRESS_MODE": "internal-only",
            "SCHEMII_ALLOWED_TARGET_HOSTS": "localhost",
            "SCHEMII_AUTH_ENABLED": "0",
            "SCHEMII_STORAGE_MODE": "memory",
        },
    )
