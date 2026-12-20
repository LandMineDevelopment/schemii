"""Installed, authenticated API against real SQLite and disposable metadata."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
import hashlib
import json
import sqlite3
import sys
from threading import Event
from unittest.mock import Mock

import anyio
import pytest

from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.sqlite import reader
from schemii.common.sqlite.catalog import SQLiteCatalog
from schemii.common.sqlite.snapshots import SnapshotRegistry
from schemii.schemii.designs import sqlite_routes as routes, sqlite_service
from schemii.schemii.designs.sqlite_document import (
    SQLiteDesignDocument,
    sqlite_document_from_catalog,
)
from schemii.schemii.designs.sqlite_export import export_sqlite_json
from tests.test_api import create_connection, create_workspace
from tests.test_snapshot_api import _READER, _client
from tests.test_snapshot_workspace_api import (
    _GENERATION,
    _LAYOUT,
    _PG,
    _actor,
    _open,
    _revoke,
    _url,
    admin as admin,
    api as api,
    profile as profile,
)
from tests.test_sqlite_catalog import _inspect, publish as publish
from tests.test_sqlite_snapshots import (
    _DATE,
    _KEY,
    _database,
    _manifest,
    root as root,
)


_MIXED = """
CREATE TABLE parent(a TEXT COLLATE NOCASE, b INTEGER, PRIMARY KEY(a,b)) STRICT, WITHOUT ROWID;
CREATE TABLE "kid's.table" (
    n, label VARCHAR(40) DEFAULT 'Exact  spaces', a TEXT, b INTEGER,
    s INTEGER AS (b+1) STORED, CHECK (b IS NULL OR b > 0),
    UNIQUE(a,b), FOREIGN KEY(a,b) REFERENCES parent
);
CREATE INDEX "Index.長" ON "kid's.table"(lower(label) DESC) WHERE label IS NOT NULL;
CREATE VIEW "View.X" AS SELECT n, s FROM "kid's.table";
CREATE TRIGGER "kid's.table" AFTER UPDATE ON "kid's.table"
BEGIN SELECT raise(ABORT, 'preserve; this  text'); END;
CREATE TABLE notes(id INTEGER PRIMARY KEY, value TEXT);
INSERT INTO notes(value) VALUES ('private-row');
"""
_EDIT = {
    "kind": "table",
    "name": "notes",
    "sql": "CREATE TABLE notes(id INTEGER PRIMARY KEY, value TEXT, status TEXT DEFAULT 'new')",
}


@pytest.fixture
def registry(root, request):
    path = _database(root, _GENERATION)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(getattr(request, "param", _MIXED))
    path.chmod(0o440)
    _manifest(
        root,
        [
            dict(
                snapshot_id=_KEY,
                generation=_GENERATION,
                label="Private profile label",
                refreshed_at=_DATE,
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        ],
    )
    yield SnapshotRegistry(root)
    assert not reader._actors and not reader._resources


@pytest.fixture
def diagram(api, profile):
    return _open(api, profile)


def _body(diagram, revision=1, edit=_EDIT):
    return {
        "expectedRevision": revision,
        "sourceFingerprint": diagram["catalog"]["fingerprint"],
        "edits": [edit],
    }


def _url_and_exports(diagram, revision=1):
    base = _url(diagram) + "/design"
    query = f"?expectedRevision={revision}"
    return base, base + "/export.json" + query, base + "/export.sql" + query


def _hidden(response, expected):
    assert response.status_code == expected, response.text
    for private in (
        "private-row",
        "Private profile label",
        _KEY,
        "kid's.table",
        "CREATE TABLE",
        "secret.db",
    ):
        assert private not in response.text


def test_save_reopen_recreate_and_preserve_original_offline(
    api, diagram, profile, root, registry, monkeypatch, publish
):
    url, document, sql = _url_and_exports(diagram)
    actor = _actor(api)
    private = (
        actor,
        profile["id"],
        profile["name"],
        _KEY,
        str(root),
        SCHEMII_CONNECTION_OWNER_ID,
        registry.fingerprint(_KEY, _GENERATION),
        "private-row",
    )
    access = api.app.state.services.connections
    monkeypatch.setattr(access, "_snapshot_registry", None)
    monkeypatch.setattr(access, "_snapshot_reader", None)
    monkeypatch.setattr(registry, "open_readonly", Mock(side_effect=AssertionError))
    monkeypatch.setattr(registry, "fingerprint", Mock(side_effect=AssertionError))
    first = api.get(url)
    assert first.status_code == 200, first.text
    initial = first.json()
    assert set(initial) == {
        "workspaceId",
        "revision",
        "sourceFingerprint",
        "saved",
        "document",
        "eligibility",
        "canEdit",
        "canExportSql",
        "unavailableReason",
        "unavailableOrdinal",
    }
    assert initial["workspaceId"] == diagram["workspace"]["id"]
    assert initial["revision"] == 1 and not initial["saved"]
    assert initial["sourceFingerprint"] == diagram["catalog"]["fingerprint"]
    assert initial["canEdit"] and initial["canExportSql"]
    assert initial["unavailableReason"] is None
    assert initial["unavailableOrdinal"] is None
    objects = initial["document"]["objects"]
    assert objects == diagram["catalog"]["objects"]
    assert all(item["protected"] for item in objects)
    for ordinal, entry in enumerate(initial["eligibility"]):
        assert set(entry) == {"ordinal", "role", "reason", "editable"}
        assert entry["ordinal"] == ordinal
        if objects[ordinal]["sql"] is None:
            assert entry["role"] == "auxiliary" and not entry["editable"]
        else:
            assert entry["role"] == "definition" and entry["editable"]
    assert api.get(document).json() == initial["document"]
    assert api.get(sql).status_code == 200
    assert api.put(_url(diagram) + "/layout", json=_LAYOUT).status_code == 200
    write = api.put(url, json=_body(diagram, 2))
    assert write.status_code == 200, write.text
    saved = write.json()
    assert saved["saved"] and saved["revision"] == 3
    assert saved["sourceFingerprint"] == initial["sourceFingerprint"]
    assert saved["document"]["fingerprint"] != initial["document"]["fingerprint"]
    assert api.get(url).json() == saved
    original = api.get(_url(diagram)).json()
    assert original["catalog"] == diagram["catalog"]
    assert original["tables"] == _LAYOUT["tables"]
    assert original["workspace"]["revision"] == 3
    for old, new in zip(objects, saved["document"]["objects"], strict=True):
        if old["name"] == "notes":
            assert new["sql"] == _EDIT["sql"]
        else:
            assert old == new
    _, document, sql = _url_and_exports(diagram, 3)
    exported = api.get(document)
    creation = api.get(sql)
    for response, kind in ((exported, "json"), (creation, "sql")):
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/" + kind
        assert (
            response.headers["content-disposition"]
            == f'attachment; filename="sqlite-design.{kind}"'
        )
        assert api.get(response.url).content == response.content
    assert exported.json() == saved["document"]
    parsed = SQLiteDesignDocument.model_validate_json(exported.content)
    assert exported.text == export_sqlite_json(parsed)
    assert parsed == sqlite_document_from_catalog(_inspect(publish(creation.text)))
    for result in (first, write, exported, creation):
        assert result.headers["cache-control"] == "no-store"
        for value in private:
            assert value not in result.text
    assert not api.app.state.services.postgres.connections
    registry.open_readonly.assert_not_called()
    registry.fingerprint.assert_not_called()


def test_revision_covers_layout_design_delete_and_downloads(api, diagram):
    url, document, sql = _url_and_exports(diagram)
    body = _body(diagram)
    _hidden(api.put(url, json={**body, "sourceFingerprint": "0" * 64}), 409)
    assert api.put(_url(diagram) + "/layout", json=_LAYOUT).status_code == 200
    for result in (api.put(url, json=body), api.get(document), api.get(sql)):
        _hidden(result, 409)
        assert result.json()["error"]["details"] == {"currentRevision": 2}
    changed = api.put(url, json=_body(diagram, 2)).json()
    assert changed["revision"] == 3
    for result in (
        api.put(_url(diagram) + "/layout", json={**_LAYOUT, "expectedRevision": 2}),
        api.delete(_url(diagram) + "?expectedRevision=2"),
        api.put(url, json=_body(diagram, 2)),
    ):
        _hidden(result, 409)
        assert result.json()["error"]["details"] == {"currentRevision": 3}
    assert api.get(url).json() == changed
    assert api.delete(_url(diagram) + "?expectedRevision=3").status_code == 204
    _hidden(api.get(url), 404)


def test_second_edit_keeps_the_first_and_updates_native_index_and_trigger(api, diagram):
    url, _, _ = _url_and_exports(diagram)
    assert api.put(url, json=_body(diagram)).status_code == 200
    edits = [
        {
            "kind": "index",
            "name": "Index.長",
            "sql": """CREATE INDEX "Index.長" ON "kid's.table"(a, b DESC)""",
        },
        {
            "kind": "trigger",
            "name": "kid's.table",
            "sql": """CREATE TRIGGER "kid's.table" AFTER INSERT ON "kid's.table"
BEGIN SELECT raise(ABORT, 'changed'); END""",
        },
    ]
    answer = api.put(url, json={**_body(diagram, 2), "edits": edits})
    assert answer.status_code == 200, answer.text
    reopened = api.get(url).json()
    assert reopened == answer.json()
    objects = {
        (item["kind"], item["name"]): item["sql"]
        for item in reopened["document"]["objects"]
    }
    for edit in [_EDIT, *edits]:
        assert objects[edit["kind"], edit["name"]] == edit["sql"]


def test_native_key_changes_can_regenerate_auxiliary_indexes(api, diagram, publish):
    url, _, sql = _url_and_exports(diagram, 2)
    edit = {
        **_EDIT,
        "sql": "CREATE TABLE notes(id INTEGER PRIMARY KEY, value TEXT UNIQUE)",
    }
    changed = api.put(url, json=_body(diagram, edit=edit))
    assert changed.status_code == 200, changed.text
    reopened = api.get(url).json()
    assert reopened == changed.json()
    assert (
        len(reopened["document"]["objects"]) == len(diagram["catalog"]["objects"]) + 1
    )
    fresh = sqlite_document_from_catalog(_inspect(publish(api.get(sql).text)))
    assert fresh.model_dump(mode="json") == reopened["document"]


@pytest.mark.parametrize(
    "registry", [_MIXED + "CREATE VIEW missing AS SELECT * FROM absent;"], indirect=True
)
def test_partial_schema_is_preserved_but_never_written_or_executed(api, diagram):
    url, document, sql = _url_and_exports(diagram)
    initial = api.get(url).json()
    assert not initial["canEdit"] and not initial["canExportSql"]
    assert initial["unavailableReason"] in {
        "protected_schema",
        "view_columns_unavailable",
    }
    assert any(e["role"] == "protected" for e in initial["eligibility"])
    for response in (api.put(url, json=_body(diagram)), api.get(sql)):
        _hidden(response, 422)
    assert api.get(document).json()["objects"] == diagram["catalog"]["objects"]
    assert api.get(url).json() == initial


@pytest.mark.parametrize(
    "registry",
    [
        _MIXED
        + 'CREATE VIEW "Monthly notes" AS WITH recent AS (SELECT * FROM notes) SELECT * FROM recent;'
    ],
    indirect=True,
)
def test_unavailable_design_identifies_blocking_definition_in_catalog_order(
    api, diagram
):
    url, document, sql = _url_and_exports(diagram)
    initial = api.get(url).json()
    assert not initial["canEdit"] and not initial["canExportSql"]
    assert initial["unavailableReason"] == "unsupported_definition"
    ordinal = initial["unavailableOrdinal"]
    assert initial["document"]["objects"][ordinal]["name"] == "Monthly notes"
    assert api.get(sql).json()["error"]["details"]["ordinal"] == ordinal
    assert api.get(document).json() == initial["document"]


def test_missing_driver_preserves_saved_json_and_disables_scratch(
    api, diagram, monkeypatch
):
    url, document, sql = _url_and_exports(diagram, 2)
    saved = api.put(url, json=_body(diagram)).json()
    monkeypatch.setitem(sys.modules, "sqlite3", None)
    view = api.get(url).json()
    assert not view["canEdit"] and not view["canExportSql"]
    assert view["unavailableReason"] == "sqlite_unavailable"
    assert view["unavailableOrdinal"] is None
    assert view["document"] == saved["document"] == api.get(document).json()
    for response in (api.get(sql), api.put(url, json=_body(diagram, 2))):
        _hidden(response, 503)
        assert response.json()["error"]["code"] == "sqlite_unavailable"


def test_only_exact_update_and_export_contracts_accepted(api, diagram):
    url, _, _ = _url_and_exports(diagram)
    valid = _body(diagram)
    for fields in (
        {"expectedRevision": True},
        {"expectedRevision": "1"},
        {"expectedRevision": 0},
        {"expectedRevision": 2**53},
        {"sourceFingerprint": "X" * 64},
        {"edits": []},
        {"edits": [{**_EDIT, "secret.db": 0}]},
        {"edits": [{**_EDIT, "sql": False}]},
        {"edits": [{**_EDIT, "kind": "schema"}]},
        {"edits": [{**_EDIT, "name": 1}]},
        {"secret.db": "secret.db"},
        {"identity": {}},
        {"catalog": {}},
        {"document": {}},
        {"path": "secret.db"},
        {"binding": {}},
        {"tables": []},
    ):
        result = api.put(url, json={**valid, **fields})
        _hidden(result, 422)
        assert result.json()["error"]["code"] == "validation_error"
    _hidden(
        api.put(
            url,
            json={
                "expected_revision": 1,
                "source_fingerprint": valid["sourceFingerprint"],
                "edits": [_EDIT],
            },
        ),
        422,
    )
    for raw in (
        b'{"secret.db":',
        json.dumps(valid).replace('"kind":', '"kind":"secret.db","kind":').encode(),
        b'{"secret.db":"' + b"x" * (16 * 1024 * 1024) + b'"}',
    ):
        _hidden(
            api.put(url, content=raw, headers={"content-type": "application/json"}), 422
        )
    for query in (
        "",
        "?expectedRevision=01",
        "?expectedRevision=1.0",
        "?expectedRevision=1&expectedRevision=2",
        "?expectedRevision=1&secret.db=1",
    ):
        _hidden(api.get(url + "/export.json" + query), 422)
    assert not api.get(url).json()["saved"]


def test_definition_failures_are_fixed_and_never_partially_saved(api, diagram):
    url, _, _ = _url_and_exports(diagram)
    before = api.get(url).json()
    for edit in (
        {**_EDIT, "name": "secret.db"},
        {**_EDIT, "sql": 'CREATE TABLE "secret.db"(x)'},
        {**_EDIT, "sql": "CREATE TABLE notes(x); SELECT 'secret.db'"},
        {**_EDIT, "sql": "CREATE TABLE notes(secret.db"},
    ):
        result = api.put(url, json=_body(diagram, edit=edit))
        _hidden(result, 422)
        error = result.json()["error"]
        assert error["code"] != "validation_error"
        if error["details"]:
            ordinal = error["details"]["ordinal"]
            assert before["document"]["objects"][ordinal]["name"] == "notes"
    failed = api.put(url, json={**_body(diagram), "edits": [_EDIT, _EDIT]})
    _hidden(failed, 422)
    assert failed.json()["error"]["code"] == "duplicate_edit"
    assert api.get(url).json() == before


@pytest.mark.parametrize(
    "registry",
    [
        "CREATE TABLE users(id TEXT, name TEXT);"
        "CREATE TABLE audit(account_id TEXT, actor TEXT);"
        "CREATE TRIGGER log AFTER INSERT ON users BEGIN "
        "INSERT INTO audit VALUES (new.id, new.name); END;"
    ],
    indirect=True,
)
def test_reordered_insert_requires_correction_before_save_and_recreation(api, diagram):
    url, _, _ = _url_and_exports(diagram)
    original = api.get(url).json()
    body = _body(
        diagram,
        edit={
            "kind": "table",
            "name": "audit",
            "sql": "CREATE TABLE audit(actor TEXT, account_id TEXT)",
        },
    )
    blocked = api.put(url, json=body)
    _hidden(blocked, 422)
    error = blocked.json()["error"]
    assert error["code"] == "positional_dependency"
    trigger = original["document"]["objects"][error["details"]["ordinal"]]
    assert trigger["name"] == "log"
    assert api.get(url).json() == original

    body["edits"].append(
        {
            "kind": "trigger",
            "name": "log",
            "sql": trigger["sql"].replace(
                "audit VALUES", "audit(account_id, actor) VALUES"
            ),
        }
    )
    saved = api.put(url, json=body)
    assert saved.status_code == 200, saved.text
    assert api.get(url).json() == saved.json()
    _, _, sql = _url_and_exports(diagram, 2)
    creation = api.get(sql)
    assert creation.status_code == 200
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(creation.text)
        db.execute("INSERT INTO users VALUES ('u1', 'Anya')")
        assert db.execute("SELECT account_id, actor FROM audit").fetchall() == [
            ("u1", "Anya")
        ]


def test_exact_grant_and_owner_required_for_every_operation(api, admin, diagram):
    url, document, sql = _url_and_exports(diagram)
    _hidden(_client(api.app).get(url), 401)
    for client in (admin, api):
        if client is api:
            _revoke(api)
        for response in (
            client.get(url),
            client.put(url, json=_body(diagram)),
            client.get(document),
            client.get(sql),
        ):
            _hidden(response, 404)


def test_validate_source_and_persisted_identity_before_use(
    api, diagram, monkeypatch, publish
):
    url, document, sql = _url_and_exports(diagram)
    store = api.app.state.services.workspaces
    read = store.get_snapshot_design
    foreign = sqlite_document_from_catalog(
        _inspect(publish("CREATE TABLE foreign_source(x);"))
    )
    different = export_sqlite_json(foreign)
    for damage in ("catalog", "fingerprint", "identity", "extra"):

        def invalid(*args, **kwargs):
            state = read(*args, **kwargs)
            if damage == "catalog":
                row = state.workspace
                return replace(
                    state,
                    workspace=replace(
                        row, catalog_json=row.catalog_json.replace("Exact", "other")
                    ),
                )
            if damage == "fingerprint":
                return replace(
                    state, design_json=different.replace(foreign.fingerprint, "0" * 64)
                )
            if damage == "extra":
                return replace(state, design_json=different[:-1] + ',"secret.db":1}')
            return replace(state, design_json=different)

        monkeypatch.setattr(store, "get_snapshot_design", invalid)
        for answer in (
            api.get(url),
            api.get(document),
            api.get(sql),
            api.put(url, json=_body(diagram)),
        ):
            _hidden(answer, 503)
            assert "foreign_source" not in answer.text


def test_persisted_desired_document_cannot_remove_unknown_source_coverage(
    api, diagram, monkeypatch
):
    # Even matching object identities cannot authorize dropping a schema-level
    # warning. Its new fingerprint is valid but no supported edit produces it.
    store = api.app.state.services.workspaces
    owner, key = _actor(api), diagram["workspace"]["id"]
    original = store._snapshots[owner][key]
    desired = sqlite_document_from_catalog(
        SQLiteCatalog.model_validate_json(original.catalog_json)
    )
    data = json.loads(original.catalog_json)
    data.pop("fingerprint")
    data["warnings"].append("unrecognized_coverage_gap")
    catalog = SQLiteCatalog.model_validate_json(json.dumps(data))
    row = replace(
        original,
        catalog_json=catalog.model_dump_json(),
        fingerprint=catalog.fingerprint,
    )
    monkeypatch.setitem(store._snapshots[owner], key, row)
    monkeypatch.setitem(
        store._snapshot_designs, (owner, key), export_sqlite_json(desired)
    )
    _, document, _ = _url_and_exports(diagram)
    _hidden(api.get(document), 503)


@pytest.mark.parametrize("change", ["revoked", "layout", "session"])
def test_change_while_preparing_save_prevents_overwrite(
    api, diagram, monkeypatch, change
):
    url, _, _ = _url_and_exports(diagram)
    store = api.app.state.services.workspaces
    actor = _actor(api)
    started, proceed = Event(), Event()
    save = store.save_snapshot_design

    def pending(*args, **kwargs):
        started.set()
        assert proceed.wait(5)
        return save(*args, **kwargs)

    monkeypatch.setattr(store, "save_snapshot_design", pending)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(api.put, url, json=_body(diagram))
        try:
            assert started.wait(5)
            if change == "layout":
                assert (
                    api.put(_url(diagram) + "/layout", json=_LAYOUT).status_code == 200
                )
            elif change == "session":
                with api.app.state.auth.store.transaction(write=True) as state:
                    state["sessions"].clear()
            else:
                _revoke(api)
        finally:
            proceed.set()
        _hidden(
            job.result(timeout=5),
            {"revoked": 404, "layout": 409, "session": 401}[change],
        )
    row = store.get_snapshot_summary(actor, diagram["workspace"]["id"])
    assert row.revision == (2 if change == "layout" else 1)


@pytest.mark.parametrize("change", ["expired", "logout", "cleared", "revoked"])
def test_authority_lost_at_publication_never_changes_design(
    api, diagram, monkeypatch, change
):
    url, _, _ = _url_and_exports(diagram)
    original = api.put(url, json=_body(diagram))
    assert original.status_code == 200
    prior = original.json()
    assert prior["revision"] == 2
    actor = _actor(api)
    auth = api.app.state.auth.store
    with auth.lock:
        (initiating,) = (
            token
            for token, s in auth.state["sessions"].items()
            if s["user_id"] == actor
        )
        roles = auth.state["roles"]
    peer = _client(api.app)
    assert peer.post("/api/v1/auth/login", json=_READER).status_code == 200
    signing_out = _client(api.app)
    signing_out.cookies.update(api.cookies)
    store = api.app.state.services.workspaces
    save = store.save_snapshot_design
    ready, release = Event(), Event()

    def pause_after_grant(*args, **kwargs):
        authorize = kwargs["authorize"]
        calls = 0

        def pause(binding):
            nonlocal calls
            authorize(binding)
            calls += 1
            if calls == 2:
                ready.set()
                assert release.wait(5)

        return save(*args, **{**kwargs, "authorize": pause})

    edit = {
        **_EDIT,
        "sql": "CREATE TABLE notes(id INTEGER PRIMARY KEY, value TEXT, pending INT)",
    }
    update = _body(diagram, revision=2, edit=edit)
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(store, "save_snapshot_design", pause_after_grant)
        job = pool.submit(api.put, url, json=update)
        try:
            assert ready.wait(5)
            if change == "logout":
                assert signing_out.post("/api/v1/auth/logout").status_code == 200
            elif change == "revoked":
                _revoke(api)
            else:
                with auth.transaction(write=True) as state:
                    if change == "cleared":
                        del state["sessions"][initiating]
                    else:
                        state["sessions"][initiating]["expires_at"] = 0
        finally:
            release.set()
        denied = job.result(timeout=5)
    if change == "revoked":
        _hidden(denied, 404)
        with auth.transaction(write=True) as state:
            state["roles"] = roles
    else:
        _hidden(denied, 401)
        assert denied.json()["error"]["code"] == "snapshot_denied"
    assert store.get_snapshot_summary(actor, diagram["workspace"]["id"]).revision == 2
    assert peer.get(url).json() == prior
    assert peer.put(url, json=update).json()["revision"] == 3


def test_delivery_rechecks_authority_after_formatting(api, diagram, monkeypatch):
    _, document, _ = _url_and_exports(diagram)
    work = routes._DesignResponse._work

    def revoke_after_build(self):
        result = work(self)
        _revoke(api)
        return result

    monkeypatch.setattr(routes._DesignResponse, "_work", revoke_after_build)
    _hidden(api.get(document), 404)


@pytest.mark.parametrize("change", ["revoked", "session", "deadline", "disconnect"])
def test_loss_after_headers_never_publishes_sql(api, diagram, monkeypatch, change):
    _, _, sql = _url_and_exports(diagram)
    original = routes._DesignResponse.__call__
    frames = []

    async def intercepted(self, scope, receive, send):
        started = asyncio.Event()

        async def disconnected():
            await started.wait()
            return {"type": "http.disconnect"}

        async def headers(message):
            frames.append(message["type"])
            if change == "revoked":
                _revoke(api)
            elif change == "session":
                with api.app.state.auth.store.transaction(write=True) as state:
                    state["sessions"].clear()
            elif change == "deadline":
                monkeypatch.setattr(
                    reader, "monotonic", lambda: self.service.budget.deadline
                )
            else:
                started.set()
                await anyio.sleep_forever()

        with anyio.fail_after(3) as timeout, pytest.raises(asyncio.CancelledError):
            await original(self, scope, disconnected, headers)
        assert not timeout.cancel_called
        await routes.Response(status_code=204)(scope, receive, send)

    monkeypatch.setattr(routes._DesignResponse, "__call__", intercepted)
    assert api.get(sql).status_code == 204
    assert frames == ["http.response.start"]


def test_one_budget_disconnect_joins_scratch_and_prevents_save(
    api, diagram, monkeypatch
):
    url, _, _ = _url_and_exports(diagram)
    validate = sqlite_service.validate_sqlite_definitions
    original = routes._DesignResponse.__call__
    active = Event()
    closed = Event()
    budgets = []
    attach = reader.ReadCancellation._attach

    def scratch(definitions, *, budget):
        budgets.append(budget)
        return validate(definitions, budget=budget)

    @contextmanager
    def connected(token, connection):
        with attach(token, connection):
            if len(budgets) == 2:
                active.set()
                assert token._stopped.wait(5)
            try:
                yield
            finally:
                if active.is_set():
                    closed.set()

    async def disconnect():
        assert await asyncio.to_thread(active.wait, 5)
        return {"type": "http.disconnect"}

    async def intercepted(self, scope, receive, send):
        try:
            await original(self, scope, disconnect, send)
        finally:
            assert closed.is_set()
            assert len(budgets) == 2 and all(b is self.service.budget for b in budgets)
            assert self.service.budget.cancel._connection is None

    with monkeypatch.context() as patch:
        patch.setattr(reader.ReadCancellation, "_attach", connected)
        patch.setattr(sqlite_service, "validate_sqlite_definitions", scratch)
        patch.setattr(routes._DesignResponse, "__call__", intercepted)
        response = api.put(url, json=_body(diagram))
        _hidden(response, 409)
        assert response.json()["error"]["code"] == "snapshot_cancelled"
    assert not api.get(url).json()["saved"]


def test_postgres_design_routes_stay_separate(api, diagram, monkeypatch):
    monkeypatch.setattr(
        sqlite_service, "validate_sqlite_definitions", Mock(side_effect=AssertionError)
    )
    profile = create_connection(api)
    workspace = create_workspace(api, profile["id"])
    pg = _PG + "/" + workspace["id"] + "/design"
    first = api.get(pg)
    assert first.status_code == 200
    _hidden(api.get(_PG + "/" + diagram["workspace"]["id"] + "/design"), 404)
    _hidden(
        api.get(
            _url(diagram).replace(diagram["workspace"]["id"], workspace["id"])
            + "/design"
        ),
        422,
    )
    assert first.json() == api.get(pg).json()
    sqlite_service.validate_sqlite_definitions.assert_not_called()
