"""Real pinned reads through the authenticated application, without a server."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
from dataclasses import replace
import hashlib
import io
import json
import logging
import re
import sqlite3
from threading import Event
from time import monotonic
from unittest.mock import Mock

import anyio
import pytest

from schemii.common.auth.service import direct_role_id
from schemii.common.backends import TargetOperation as Op
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.service import ProductConnectionAccess
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.common.sqlite import reader
from schemii.common.sqlite.catalog import SQLiteCatalog
from schemii.common.sqlite.errors import SnapshotError
from schemii.common.sqlite.snapshots import SnapshotRegistry
from schemii.schemii.console import snapshot_reads
from schemii.schemii.console import snapshot_routes as routes
from tests.test_snapshot_api import _ACCOUNTS, _ADMIN, _CAPS, _ROLES, _client, _grant
from tests.test_snapshot_workspace_api import (
    _GENERATION,
    _access,
    _actor,
    _open,
    _revoke,
    _url,
    admin as admin,
    api as api,
    profile as profile,
)
from tests.test_sqlite_snapshots import (
    _DATE,
    _KEY,
    _OTHER,
    _database,
    _manifest,
    root as root,
)


_TABLE = 'Mixed."Name'
_PRIVATE = "never-leak-this-value"
_SELECT = "SELECT value FROM main.items"


@pytest.fixture
def registry(root):
    entries = []
    for key, label in ((_KEY, _PRIVATE), (_OTHER, "other row")):
        path = _database(root, _GENERATION, key)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE items(value TEXT);
                CREATE TABLE "Mixed.""Name"(id INTEGER PRIMARY KEY, loose);
                CREATE VIEW hidden AS SELECT * FROM items;
            """)
            db.execute("INSERT INTO items VALUES (?)", (label,))
            db.executemany(
                'INSERT INTO "Mixed.""Name"(loose) VALUES (?)',
                [
                    (value,)
                    for value in [
                        -(2**63),
                        2**63 - 1,
                        1.25,
                        "123",
                        None,
                        bytes(range(50)),
                        *range(1000),
                    ]
                ],
            )
            db.commit()
        path.chmod(0o440)
        entries.append(
            dict(
                snapshot_id=key,
                generation=_GENERATION,
                refreshed_at=_DATE,
                label=label,
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        )
    _manifest(root, entries)
    yield SnapshotRegistry(root)
    assert not reader._actors and not reader._resources


@pytest.fixture
def document(api, profile):
    return _open(api, profile)


def _reads(document):
    return _url(document) + "/reads"


def _same_grant(api, profile, document):
    # An earlier inspection with different catalog coverage can coexist with
    # the current diagram. They authorize against one immutable target.
    saved = api.app.state.services.workspaces._snapshots[_actor(api)]
    original = saved[document["workspace"]["id"]]
    earlier = SQLiteCatalog(identity=original.binding.identity, objects=(), warnings=())
    saved[original.id] = replace(
        original,
        catalog_json=earlier.model_dump_json(),
        fingerprint=earlier.fingerprint,
    )
    prior = api.get(_url(document)).json()
    current = _open(api, profile)
    assert _url(prior) != _url(current)
    return prior, current


def _reserve(api, document, operation="query"):
    response = api.post(
        _reads(document),
        json=dict(
            operation=operation, fingerprint=document["workspace"]["fingerprint"]
        ),
    )
    assert response.status_code == 201, response.text
    receipt = response.json()
    assert set(receipt) == {"readId", "expiresInSeconds"}
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", receipt["readId"])
    assert receipt["expiresInSeconds"] == 30
    return _reads(document) + "/" + receipt["readId"]


def _run(api, document, *, sql=_SELECT, table=None):
    body = (
        dict(operation="query", sql=sql)
        if table is None
        else dict(operation="browse", table=table)
    )
    url = _reserve(api, document, body["operation"])
    response = api.post(url + "/run", json=body)
    assert response.status_code == 200, response.text
    assert response.json() == dict(readId=url.rsplit("/", 1)[1], expiresInSeconds=120)
    return url


def _hidden(response, status, code=None):
    assert response.status_code == status, response.text
    if code:
        assert response.json()["error"]["code"] == code
    for value in (
        _PRIVATE,
        _KEY,
        _OTHER,
        _TABLE,
        _SELECT,
        POOL,
        "sqlite_",
        "CREATE TABLE",
    ):
        assert value not in response.text


def test_exact_browse_retains_one_prefix_and_exports_all_pages(
    api, document, monkeypatch
):
    native = api.app.state.services.connections._snapshot_reader
    read = Mock(wraps=native.read)
    monkeypatch.setattr(native, "read", read)
    url = _run(api, document, table=_TABLE)
    first = api.get(url + "?offset=0&limit=6")
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    page = first.json()
    rows = page.pop("rows")
    assert page == dict(
        columns=["id", "loose"],
        offset=0,
        limit=6,
        totalRows=1000,
        hasMore=True,
        possiblyIncomplete=True,
        stableKey=True,
    )
    assert [r[1] for r in rows] == [
        dict(storageClass="integer", value=str(-(2**63))),
        dict(storageClass="integer", value=str(2**63 - 1)),
        dict(storageClass="real", value="1.25"),
        dict(storageClass="text", value="123"),
        dict(storageClass="null", value=None),
        dict(
            storageClass="blob",
            previewHex=bytes(range(32)).hex(),
            byteLength=50,
            truncated=True,
        ),
    ]
    assert api.get(url + "?offset=0&limit=6").json()["rows"] == rows
    last = api.get(url + "?offset=999").json()
    assert last["limit"] == 50 and not last["hasMore"] and last["possiblyIncomplete"]
    assert last["rows"][0][0]["value"] == "1000"
    exported = api.get(url + "/export.csv")
    assert exported.status_code == 200 and exported.headers["content-type"].startswith(
        "text/csv"
    )
    assert (
        exported.headers["content-disposition"] == 'attachment; filename="snapshot.csv"'
    )
    records = list(csv.reader(io.StringIO(exported.content.decode("utf-8-sig"))))
    assert len(records) == 1001 and records[0] == ["id", "loose"]
    assert records[-1] == ["1000", "993"]
    assert read.call_count == 1
    assert not api.app.state.services.postgres.connections


def test_query_passes_exact_sql_and_one_budget_and_requires_both_export_checks(
    api, document, registry, monkeypatch
):
    calls = []
    budgets = []
    access = ProductConnectionAccess.check_operation
    native = api.app.state.services.connections._snapshot_reader
    read = Mock(wraps=native.read)
    digest = registry.fingerprint(_KEY, _GENERATION)

    def checked(self, actor, profile, operation, **kwargs):
        calls.append(operation)
        budgets.append((kwargs["deadline"], kwargs["cancel"]))
        assert kwargs["expected"].identity.profile_id == profile
        return access(self, actor, profile, operation, **kwargs)

    monkeypatch.setattr(ProductConnectionAccess, "check_operation", checked)
    monkeypatch.setattr(native, "read", read)
    sql = "  SeLeCt value, NULL AS x FROM items; "
    url = _run(api, document, sql=sql)
    read.assert_called_once()
    args, kwargs = read.call_args
    assert callable(args[0]) and args[1:] == (sql, ())
    assert kwargs["expected_sha256"] == digest
    assert (kwargs["deadline"], kwargs["cancel"]) == budgets[-1]
    page = api.get(url).json()
    assert not page["possiblyIncomplete"] and not page["stableKey"]
    assert page["rows"] == [
        [
            dict(storageClass="text", value=_PRIVATE),
            dict(storageClass="null", value=None),
        ]
    ]
    calls.clear()
    budgets.clear()
    exported = api.get(url + "/export.csv")
    assert exported.status_code == 200 and _PRIVATE in exported.text
    assert calls.count(Op.CSV_EXPORT) >= 2 and calls.count(Op.CONSOLE_READ) >= 2
    assert len(set(budgets)) == 1
    read.assert_called_once()


def test_bad_inputs_never_echo_or_execute_and_retire_failed_reads(
    api, document, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="schemii.http")
    native = api.app.state.services.connections._snapshot_reader
    read = Mock(wraps=native.read)
    monkeypatch.setattr(native, "read", read)
    url = _reads(document)
    fingerprint = document["workspace"]["fingerprint"]
    _hidden(api.post(url, json=dict(operation="query", fingerprint="0" * 64)), 409)
    for body in (
        dict(operation="query", fingerprint=fingerprint, path=_PRIVATE),
        dict(operation="raw", fingerprint=fingerprint),
        dict(operation="browse", fingerprint=fingerprint, **{_PRIVATE: True}),
    ):
        _hidden(api.post(url, json=body), 422)
    for body in (
        dict(operation="browse", table="items", sql=_PRIVATE),
        dict(operation="browse", table="items", **{_PRIVATE: "bad"}),
        dict(operation="browse", table="Items"),
        dict(operation="browse", table="hidden"),
        dict(operation="browse", table='items" WHERE 1 --'),
        dict(operation="query", sql=_SELECT),
    ):
        reserved = _reserve(api, document, "browse")
        denied = api.post(reserved + "/run", json=body)
        _hidden(denied, 410 if body["operation"] == "query" else 422)
        _hidden(api.get(reserved), 410)
    read.assert_not_called()
    for sql in (
        "DELETE FROM items",
        "SELECT * FROM items; SELECT 2",
        "PRAGMA table_info(items)",
        "SELECT * FROM hidden",
        f"SELECT {_PRIVATE}",
    ):
        reserved = _reserve(api, document)
        response = api.post(reserved + "/run", json={"operation": "query", "sql": sql})
        _hidden(response, 422, "snapshot_denied")
        assert sql not in response.text
        _hidden(api.get(reserved), 410)
    for sql in (
        "SELECT " + "1" * 9000,
        "SELECT " + "1" * 66000,
        'SELECT * FROM "Mixed.""Name"',
    ):
        reserved = _reserve(api, document)
        response = api.post(reserved + "/run", json=dict(operation="query", sql=sql))
        _hidden(response, 422, "snapshot_limit")
        _hidden(api.get(reserved), 410)
    assert _PRIVATE not in caplog.text and _SELECT not in caplog.text
    assert not api.app.state.services.postgres.connections


def test_owner_and_resource_isolation_even_with_identical_catalogs(
    admin, api, profile, document
):
    assert (
        admin.patch(f"{_ACCOUNTS}/{_actor(admin)}", json=_access(profile)).status_code
        == 200
    )
    second = admin.post(
        _ADMIN, json=dict(snapshotId=_OTHER, generation=_GENERATION)
    ).json()
    actor = _actor(api)
    grants = {
        "direct_access": {
            "capabilities": _CAPS,
            "connections": [_grant(profile), _grant(second)],
        }
    }
    assert admin.patch(f"{_ACCOUNTS}/{actor}", json=grants).status_code == 200
    other = _open(api, second)
    assert document["catalog"] == other["catalog"]
    url = _run(api, document)
    same_id = _reads(other) + "/" + url.rsplit("/", 1)[1]
    for method in (admin.get, admin.delete):
        _hidden(method(url), 404)
    _hidden(api.get(same_id), 410)
    assert api.delete(same_id).status_code == 204
    second_url = _run(api, other)
    assert _PRIVATE in api.get(url).text and "other row" in api.get(second_url).text
    assert api.delete(url).status_code == api.delete(url).status_code == 204
    _hidden(api.get(url), 410)
    assert "other row" in api.get(second_url).text
    assert _client(admin.app).get(second_url).status_code == 401


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_product_denial_retires_only_verified_actor_reads(
    admin, api, profile, document, method
):
    assert (
        admin.patch(f"{_ACCOUNTS}/{_actor(admin)}", json=_access(profile)).status_code
        == 200
    )
    peer = _run(admin, _open(admin, profile))
    url = _run(api, document)
    reservation = _reserve(api, document)
    account = f"{_ACCOUNTS}/{_actor(api)}"
    # Neither an unauthenticated caller nor an origin failure proves access loss.
    _hidden(_client(api.app).get(url), 401)
    _hidden(api.delete(url, headers={"origin": "https://invalid.example"}), 403)
    _hidden(api.get(_ACCOUNTS), 403)
    assert api.get(url).status_code == 200
    access = {"direct_access": {"capabilities": ["schemer:access"]}}
    assert admin.patch(account, json=access).status_code == 200
    _hidden(api.request(method, url), 403)
    assert admin.patch(account, json=_access(profile)).status_code == 200
    _hidden(api.get(url), 410)
    _hidden(
        api.post(reservation + "/run", json=dict(operation="query", sql=_SELECT)), 410
    )
    assert api.get(_run(api, document)).status_code == 200
    assert admin.get(peer).status_code == 200


def _independent_reads(admin, api, profile):
    """Same target under a different actor, and another target under this actor."""
    account = f"{_ACCOUNTS}/{_actor(api)}"
    other = admin.post(
        _ADMIN, json=dict(snapshotId=_OTHER, generation=_GENERATION)
    ).json()
    grants = _access(profile)
    grants["direct_access"]["connections"].append(_grant(other))
    assert admin.patch(account, json=grants).status_code == 200
    assert (
        admin.patch(f"{_ACCOUNTS}/{_actor(admin)}", json=_access(profile)).status_code
        == 200
    )
    peer = _run(admin, _open(admin, profile))
    independent = _run(api, _open(api, other))
    return other, grants, peer, independent


@pytest.mark.parametrize(
    "change", ["direct", "membership", "grant", "delete", "covered"]
)
def test_unobserved_grant_loss_ends_original_reads(
    admin, api, profile, document, change
):
    prior, current = _same_grant(api, profile, document)
    account = f"{_ACCOUNTS}/{_actor(api)}"
    other, grants, peer, independent = _independent_reads(admin, api, profile)
    page = _run(api, prior)
    export = _run(api, current, table="items")
    reservation = _reserve(api, current)
    role = dict(
        name="Readers",
        user_ids=[_actor(api)],
        capabilities=_CAPS,
        connections=[_grant(profile)],
    )

    if change != "direct":
        added = admin.post(_ROLES, json=role)
        assert added.status_code == 201
        path = f"{_ROLES}/{added.json()['id']}"
    if change != "covered":
        assert admin.patch(account, json=_access(other)).status_code == 200

    # No read, cancellation, maintenance tick or authorization probe between
    # dropping the last qualifying path and granting the same target again.
    if change == "direct":
        assert admin.patch(account, json=grants).status_code == 200
    elif change == "delete":
        assert admin.delete(path).status_code == 204
        assert admin.post(_ROLES, json=role).status_code == 201
    else:
        field = "user_ids" if change == "membership" else "connections"
        assert admin.put(path, json={**role, field: []}).status_code == 200
        assert admin.put(path, json=role).status_code == 200

    outcomes = [
        api.get(page),
        api.get(export + "/export.csv"),
        api.post(reservation + "/run", json=dict(operation="query", sql=_SELECT)),
    ]
    if change == "covered":
        assert [r.status_code for r in outcomes] == [200, 200, 200]
    else:
        assert [r.status_code for r in outcomes] == [410, 410, 410]
        for response in outcomes:
            _hidden(response, 410, "snapshot_stale")
        assert _PRIVATE in api.get(_run(api, current)).text
    assert _PRIVATE in admin.get(peer).text
    assert "other row" in api.get(independent).text


def test_regrant_during_export_cannot_publish_a_previously_formatted_body(
    admin, api, profile, document, monkeypatch
):
    path = _run(api, document)
    account = f"{_ACCOUNTS}/{_actor(api)}"
    ready, release = Event(), Event()
    original = routes._ReadResponse._work

    def paused(*args):
        body = original(*args)
        ready.set()
        assert release.wait(5)
        return body

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(routes._ReadResponse, "_work", paused)
        job = pool.submit(api.get, path + "/export.csv")
        try:
            assert ready.wait(5)
            revoked = {"direct_access": {"capabilities": _CAPS}}
            assert admin.patch(account, json=revoked).status_code == 200
            assert admin.patch(account, json=_access(profile)).status_code == 200
        finally:
            release.set()
        _hidden(job.result(timeout=5), 409, "snapshot_cancelled")
    assert not api.app.state.snapshot_reads._handles
    assert _PRIVATE in api.get(_run(api, document)).text


def test_lost_grant_releases_capacity_without_waiting_for_a_read(
    admin, api, profile, document
):
    account = f"{_ACCOUNTS}/{_actor(api)}"
    for _ in range(4):
        _run(api, document)
    actor = _actor(api)
    with pytest.raises(RuntimeError, match="rollback"):
        with api.app.state.auth.store.transaction(write=True) as state:
            state["roles"][direct_role_id(actor)]["connections"] = []
            raise RuntimeError("rollback")
    reads = api.app.state.snapshot_reads
    assert len(reads._handles) == 4
    revoked = {"direct_access": {"capabilities": _CAPS}}
    assert admin.patch(account, json=revoked).status_code == 200
    assert not reads._handles
    assert admin.patch(account, json=_access(profile)).status_code == 200
    assert _PRIVATE in api.get(_run(api, document)).text


def test_observed_grant_loss_fences_sibling_exports_after_regrant(
    admin, api, profile, document, registry, monkeypatch
):
    prior, current = _same_grant(api, profile, document)
    actor = _actor(api)
    account = f"{_ACCOUNTS}/{actor}"
    other, grants, peer, independent = _independent_reads(admin, api, profile)
    sibling = _run(api, prior)
    reservation = _reserve(api, prior)
    urls = [_run(api, current), _run(api, current, table="items")]
    # Losing one direct grant is harmless while a complete role still covers it.
    role = admin.post(
        _ROLES,
        json=dict(
            name="Readers",
            user_ids=[actor],
            capabilities=_CAPS,
            connections=[_grant(profile)],
        ),
    )
    assert role.status_code == 201
    assert admin.patch(account, json=_access(other)).status_code == 200
    assert _PRIVATE in api.get(sibling).text
    reads = api.app.state.snapshot_reads
    gates = {url.rsplit("/", 1)[1]: (Event(), Event()) for url in urls}
    original = routes._ReadResponse._work

    def pause_csv(self, budget):
        response = original(self, budget)
        ready, release = gates[self.service.read_id]
        ready.set()
        assert release.wait(5)
        return response

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(routes._ReadResponse, "_work", pause_csv)
        jobs = [pool.submit(api.get, url + "/export.csv") for url in urls]
        first, second = gates.values()
        try:
            assert first[0].wait(5) and second[0].wait(5)
            with monkeypatch.context() as outage:
                outage.setattr(
                    registry,
                    "fingerprint",
                    Mock(side_effect=SnapshotError("snapshot_unavailable")),
                )
                # Emulate the committed role edit independently of admin retry policy.
                with api.app.state.auth.store.transaction(write=True) as state:
                    state["roles"][role.json()["id"]]["connections"] = []
                first[1].set()
                _hidden(jobs[0].result(timeout=5), 404)
                registry.fingerprint.assert_not_called()
            assert admin.patch(account, json=grants).status_code == 200
        finally:
            first[1].set()
            second[1].set()
        _hidden(jobs[1].result(timeout=5), 409, "snapshot_cancelled")

    assert set(reads._handles) == {url.rsplit("/", 1)[1] for url in (peer, independent)}
    for url in [*urls, sibling]:
        _hidden(api.get(url), 410)
    _hidden(
        api.post(reservation + "/run", json=dict(operation="query", sql=_SELECT)), 410
    )
    assert _PRIVATE in admin.get(peer).text
    assert "other row" in api.get(independent).text
    assert _PRIVATE in api.get(_run(api, current) + "/export.csv").text


@pytest.mark.parametrize("operation", ["query", "browse"])
@pytest.mark.parametrize(
    ("stage", "loss"),
    [(1, "grant"), (3, "replacement"), (5, "grant")],
    ids=["admission", "pinned", "final"],
)
def test_native_loss_retires_siblings_before_the_reader_unwinds(
    admin, api, profile, document, monkeypatch, operation, stage, loss
):
    prior, current = _same_grant(api, profile, document)
    _, _, peer, independent = _independent_reads(admin, api, profile)
    sibling = _run(api, prior)
    pending = _reserve(api, current)
    url = _reserve(api, current, operation)
    body = (
        dict(operation=operation, sql=_SELECT)
        if operation == "query"
        else dict(operation=operation, table="items")
    )
    role = direct_role_id(_actor(api))
    store = api.app.state.auth.store
    formatted, publish, restored, unwind = Event(), Event(), Event(), Event()
    work = routes._ReadResponse._work
    authorize = reader._authorize
    calls = 0

    def delay_export(self, budget):
        response = work(self, budget)
        if self.service.publication.export:
            formatted.set()
            assert publish.wait(5)
        return response

    def brief_loss(*args):
        nonlocal calls
        calls += 1
        if calls != stage:
            return authorize(*args)
        try:
            if loss == "replacement":
                targets = api.app.state.services.connections._snapshot_store()
                changed = targets.resolve_snapshot(profile["id"]).model_copy(
                    update={"revision": profile["revision"] + 1}
                )
                with monkeypatch.context() as patch:
                    patch.setattr(
                        targets, "resolve_snapshot", Mock(return_value=changed)
                    )
                    return authorize(*args)
            with store.transaction(write=True) as state:
                grants = state["roles"][role]["connections"]
                state["roles"][role]["connections"] = [
                    grant for grant in grants if grant["connection_id"] != profile["id"]
                ]
            try:
                return authorize(*args)
            finally:
                with store.transaction(write=True) as state:
                    state["roles"][role]["connections"] = grants
        finally:
            # Publish while authority is restored but the reader has not yet
            # returned to the service for another metadata guard.
            restored.set()
            assert unwind.wait(5)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(routes._ReadResponse, "_work", delay_export)
        export = pool.submit(api.get, sibling + "/export.csv")
        try:
            assert formatted.wait(5)
            patch.setattr(reader, "_authorize", brief_loss)
            run = pool.submit(api.post, url + "/run", json=body)
            assert restored.wait(5)
            publish.set()
            csv_response = export.result(timeout=5)
            reserved = (
                pending.rsplit("/", 1)[1] in api.app.state.snapshot_reads._handles
            )
        finally:
            publish.set()
            unwind.set()
        response = run.result(timeout=5)
    assert not reserved
    if loss == "grant":
        _hidden(response, 404, "workspace_not_found")
    else:
        _hidden(response, 409, "target_changed")
    _hidden(csv_response, 409, "snapshot_cancelled")
    assert set(api.app.state.snapshot_reads._handles) == {
        url.rsplit("/", 1)[1] for url in (peer, independent)
    }
    assert _PRIVATE in admin.get(peer).text
    assert "other row" in api.get(independent).text
    assert _PRIVATE in api.get(_run(api, current)).text


def test_transient_native_authorization_failure_does_not_revoke_siblings(
    api, document, monkeypatch
):
    sibling = _run(api, document)
    pending = _reserve(api, document)
    url = _reserve(api, document)
    authorize = reader._authorize
    targets = api.app.state.services.connections._snapshot_store()

    def outage(*args):
        with monkeypatch.context() as patch:
            patch.setattr(
                targets,
                "resolve_snapshot",
                Mock(side_effect=MetadataStorageUnavailableError(_PRIVATE)),
            )
            return authorize(*args)

    with monkeypatch.context() as patch:
        patch.setattr(reader, "_authorize", outage)
        _hidden(
            api.post(url + "/run", json=dict(operation="query", sql=_SELECT)),
            503,
            "snapshot_unavailable",
        )
    _hidden(api.get(url), 410)
    _hidden(
        api.post(
            pending + "/run", json=dict(operation="query", sql="SELECT * FROM hidden")
        ),
        422,
        "snapshot_denied",
    )
    assert _PRIVATE in api.get(sibling + "/export.csv").text


@pytest.mark.parametrize("change", ["missing", "different_catalog"])
def test_workspace_loss_retires_its_reads_without_revoking_the_binding(
    api, profile, document, change
):
    prior, current = _same_grant(api, profile, document)
    other = _run(api, prior)
    stopped = _run(api, current)
    sibling = _run(api, current)
    saved = api.app.state.services.workspaces._snapshots[_actor(api)]
    original = saved[current["workspace"]["id"]]
    if change == "missing":
        del saved[original.id]
        _hidden(api.delete(stopped), 404)
    else:
        saved[original.id] = replace(saved[prior["workspace"]["id"]], id=original.id)
        _hidden(api.get(stopped), 409)
    saved[original.id] = original
    _hidden(api.get(sibling), 410)
    assert _PRIVATE in api.get(other).text


def test_grant_loss_stops_a_reservation_checking_another_saved_catalog(
    admin, api, profile, document, monkeypatch
):
    prior, current = _same_grant(api, profile, document)
    account = f"{_ACCOUNTS}/{_actor(api)}"
    ready, release = Event(), Event()
    check = ProductConnectionAccess.check_operation
    observer = _run(api, current)

    def waiting(*args, **kwargs):
        ready.set()
        assert release.wait(5)
        return check(*args, **kwargs)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(ProductConnectionAccess, "check_operation", waiting)
        pending = pool.submit(
            api.post,
            _reads(prior),
            json=dict(operation="query", fingerprint=prior["workspace"]["fingerprint"]),
        )
        try:
            assert ready.wait(5)
            _revoke(api)
            _hidden(api.delete(observer), 404)
            assert admin.patch(account, json=_access(profile)).status_code == 200
        finally:
            release.set()
        _hidden(pending.result(timeout=5), 409, "snapshot_cancelled")
    assert not api.app.state.snapshot_reads._handles
    assert _PRIVATE in api.get(_run(api, prior)).text


def test_outage_query_denial_and_stop_leave_other_reads_usable(
    api, document, registry, monkeypatch
):
    sibling = _run(api, document)
    failed = _run(api, document)
    with monkeypatch.context() as patch:
        patch.setattr(
            registry,
            "fingerprint",
            Mock(side_effect=SnapshotError("snapshot_unavailable")),
        )
        _hidden(api.get(failed), 503)
    _hidden(api.get(failed), 410)
    with monkeypatch.context() as patch:
        patch.setattr(
            ProductConnectionAccess,
            "snapshot_workspace_profile",
            Mock(side_effect=MetadataStorageUnavailableError()),
        )
        _hidden(
            api.post(
                _reads(document), json=dict(operation="query", fingerprint="0" * 64)
            ),
            503,
        )
    _hidden(
        api.post(_reads(document), json=dict(operation="query", fingerprint="0" * 64)),
        409,
    )
    denied = _reserve(api, document)
    _hidden(
        api.post(
            denied + "/run", json=dict(operation="query", sql="DELETE FROM items")
        ),
        422,
    )
    assert api.delete(_reserve(api, document)).status_code == 204
    assert _PRIVATE in api.get(sibling + "/export.csv").text


@pytest.mark.parametrize("loss", ["delete", "prune", "grant", "file"])
def test_formatted_response_rechecks_before_first_send(
    api, document, registry, monkeypatch, loss
):
    url = _run(api, document)
    reads = api.app.state.snapshot_reads
    ready, release = Event(), Event()
    original = routes._ReadResponse._work

    def paused(*args):
        response = original(*args)
        ready.set()
        assert release.wait(5)
        return response

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(routes._ReadResponse, "_work", paused)
        job = pool.submit(api.get, url + "/export.csv")
        try:
            assert ready.wait(5)
            if loss == "delete":
                assert api.delete(url).status_code == 204
            elif loss == "prune":
                patch.setattr(snapshot_reads, "monotonic", lambda: monotonic() + 121)
                reads.prune()
            elif loss == "file":
                patch.setattr(registry, "fingerprint", Mock(return_value="e" * 64))
            else:
                _revoke(api)
        finally:
            release.set()
        _hidden(job.result(timeout=5), 404 if loss == "grant" else 409)
    assert not reads._handles


def test_stalled_exports_hold_capacity_until_the_last_frame(api, document, monkeypatch):
    url = _run(api, document)
    reads = api.app.state.snapshot_reads
    key = url.rsplit("/", 1)[1]
    original = routes._ReadResponse.__call__
    started, release = [Event(), Event()], Event()
    tickets = iter(started)

    async def delayed(self, scope, receive, send):
        ticket = next(tickets, None)

        async def slow(message):
            if ticket and message["type"] == "http.response.body":
                ticket.set()
                assert await asyncio.to_thread(release.wait, 5)
            await send(message)

        await original(self, scope, receive, slow)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(routes._ReadResponse, "__call__", delayed)
        jobs = [pool.submit(api.get, url + "/export.csv") for _ in started]
        try:
            assert all(event.wait(5) for event in started)
            active = len(reads._handles[key].active)
            third = api.get(url + "/export.csv")
            assert (active, third.status_code) == (2, 503)
            _hidden(third, 503, "snapshot_busy")
            assert len(reads._handles[key].active) == 2
        finally:
            release.set()
        assert [job.result(timeout=5).status_code for job in jobs] == [200, 200]
    assert not reads._handles[key].active
    assert api.get(url).status_code == 200


@pytest.mark.parametrize("frame", ["http.response.start", "http.response.body"])
@pytest.mark.parametrize("stop", ["delete", "prune", "sibling_grant_loss"])
def test_retirement_interrupts_a_stalled_page_send(
    api, document, monkeypatch, frame, stop
):
    url = _run(api, document)
    if stop == "sibling_grant_loss":
        sibling = _reserve(api, document)
    stalled = Event()
    original = routes._ReadResponse.__call__
    published = []

    async def interrupted(self, scope, receive, send):
        async def slow(message):
            if message["type"] == frame:
                stalled.set()
                await anyio.sleep_forever()
            if message["type"] == "http.response.body":
                published.append(message["body"])

        with anyio.fail_after(3) as timeout, pytest.raises(asyncio.CancelledError):
            await original(self, scope, receive, slow)
        assert not timeout.cancel_called
        await routes.Response(status_code=204)(scope, receive, send)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(routes._ReadResponse, "__call__", interrupted)
        job = pool.submit(api.get, url)
        assert stalled.wait(5)
        if stop == "delete":
            assert api.delete(url).status_code == 204
        elif stop == "sibling_grant_loss":
            _revoke(api)
            _hidden(api.delete(sibling), 404)
        else:
            patch.setattr(snapshot_reads, "monotonic", lambda: monotonic() + 121)
            api.app.state.snapshot_reads.prune()
        assert job.result(timeout=5).status_code == 204
    assert not published and not api.app.state.snapshot_reads._handles


@pytest.mark.parametrize("loss", ["grant", "expiry"])
def test_loss_after_headers_aborts_before_private_body(
    api, document, monkeypatch, loss
):
    url = _run(api, document)
    original = routes._ReadResponse.__call__
    frames = []

    async def intercepted(self, scope, receive, send):
        async def headers(message):
            frames.append(message["type"])
            if loss == "grant":
                _revoke(api)
            else:
                monkeypatch.setattr(
                    snapshot_reads, "monotonic", lambda: monotonic() + 121
                )

        with pytest.raises(asyncio.CancelledError):
            await original(self, scope, receive, headers)
        await routes.Response(status_code=204)(scope, receive, send)

    monkeypatch.setattr(routes._ReadResponse, "__call__", intercepted)
    assert api.get(url + "/export.csv").status_code == 204
    assert frames == ["http.response.start"]
    assert not api.app.state.snapshot_reads._handles


@pytest.mark.parametrize("stage", ["run", "page", "export"])
def test_revocation_while_waiting_or_serializing_prevents_publication(
    api, document, stage, monkeypatch
):
    ready = Event()
    release = Event()
    if stage == "run":
        url = _reserve(api, document)
        target, method = api.app.state.services.connections._snapshot_reader, "read"
    else:
        url = _run(api, document)
        target, method = (
            (routes, "format_csv")
            if stage == "export"
            else (routes.Page, "model_dump_json")
        )
    original = getattr(target, method)

    def blocked(*args, **kwargs):
        result = original(*args, **kwargs)
        ready.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(target, method, blocked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        if stage == "run":
            job = pool.submit(
                api.post, url + "/run", json=dict(operation="query", sql=_SELECT)
            )
        else:
            job = pool.submit(
                api.get, url + ("/export.csv" if stage == "export" else "")
            )
        try:
            assert ready.wait(5) and not job.done()
            _revoke(api)
        finally:
            release.set()
        _hidden(job.result(timeout=5), 404)
    _hidden(api.get(url), 404)


def test_session_loss_during_native_read_withholds_and_retires(
    api, document, monkeypatch
):
    url = _reserve(api, document)
    original = reader.policy.check_plan

    def logout(*args, **kwargs):
        original(*args, **kwargs)
        with api.app.state.auth.store.transaction(write=True) as state:
            state["sessions"].clear()

    monkeypatch.setattr(reader.policy, "check_plan", logout)
    _hidden(api.post(url + "/run", json=dict(operation="query", sql=_SELECT)), 401)


def test_expired_wait_cancel_and_failed_replay_do_not_restore_a_result(
    api, document, monkeypatch
):
    url = _reserve(api, document)
    request = dict(operation="query", sql=_SELECT)
    started = now = monotonic()
    monkeypatch.setattr(reader, "monotonic", lambda: now)
    original = reader.policy.check_plan

    def timeout(*args, **kwargs):
        nonlocal now
        original(*args, **kwargs)
        now = started + reader._LIFETIME_SECONDS

    with monkeypatch.context() as patch:
        patch.setattr(reader.policy, "check_plan", timeout)
        _hidden(api.post(url + "/run", json=request), 504, "snapshot_timeout")
    _hidden(api.get(url), 410)
    url = _run(api, document)
    response = api.post(url + "/run", json=request)
    _hidden(response, 410)
    _hidden(api.get(url), 410)
    url = _run(api, document)
    _hidden(api.get(url + "?limit=101"), 422)
    _hidden(api.get(url), 410)
    for query in ("offset=0&offset=1", "actor=ignored", "limit=0", "offset=2"):
        url = _run(api, document)
        _hidden(api.get(url + "?" + query), 422)
        _hidden(api.get(url), 410)


def test_cancel_during_execution_joins_and_releases_permits(api, document, monkeypatch):
    url = _reserve(api, document)
    native = api.app.state.services.connections._snapshot_reader
    original = native.read
    executing = Event()

    def read(*args, **kwargs):
        nonlocal signal
        signal = kwargs["cancel"]
        return original(*args, **kwargs)

    def block(*args):
        executing.set()
        assert signal._connection is not None
        assert signal._stopped.wait(5)

    signal = None
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(native, "read", read)
        patch.setattr(reader.policy, "check_plan", block)
        job = pool.submit(
            api.post, url + "/run", json=dict(operation="query", sql=_SELECT)
        )
        assert executing.wait(5)
        assert api.delete(url).status_code == 204
        _hidden(job.result(timeout=5), 409, "snapshot_cancelled")
        assert (
            signal._connection is None and not reader._actors and not reader._resources
        )
    _hidden(api.get(url), 410)
    assert api.get(_run(api, document)).status_code == 200


def test_busy_changed_file_and_invalid_saved_evidence_never_publish(
    api, document, profile, registry, monkeypatch
):
    services = api.app.state.services
    url = _reserve(api, document)
    with services.connections._lock_for(POOL, profile["id"]):
        _hidden(
            api.post(url + "/run", json=dict(operation="query", sql=_SELECT)),
            503,
            "snapshot_busy",
        )
    _hidden(api.get(url), 410)
    url = _run(api, document)
    with monkeypatch.context() as patch:
        patch.setattr(registry, "fingerprint", Mock(return_value="a" * 64))
        _hidden(api.get(url), 409)
    _hidden(api.get(url), 410)
    url = _run(api, document)
    saved = services.workspaces._snapshots[_actor(api)]
    key = document["workspace"]["id"]
    current = saved[key]
    bad = json.loads(current.catalog_json)
    bad["objects"][0]["sql"] = _PRIVATE
    saved[key] = replace(current, catalog_json=json.dumps(bad))
    _hidden(api.get(url + "/export.csv"), 503)
    saved[key] = current
    _hidden(api.get(url), 410)


def test_disconnect_signals_open_reader_and_joins_before_return(
    api, document, monkeypatch
):
    url = _reserve(api, document)
    entered = Event()
    closed = Event()
    original = routes._ReadResponse.__call__
    native = api.app.state.services.connections._snapshot_reader
    execute = native.read

    async def disconnected():
        assert await anyio.to_thread.run_sync(entered.wait, 5)
        return {"type": "http.disconnect"}

    async def call(self, scope, receive, send):
        try:
            await original(self, scope, disconnected, send)
        finally:
            assert closed.is_set()
            assert signal._connection is None
            assert not reader._actors and not reader._resources

    def read(*args, **kwargs):
        nonlocal signal
        signal = kwargs["cancel"]
        try:
            return execute(*args, **kwargs)
        finally:
            closed.set()

    def active(*args):
        entered.set()
        assert signal._connection is not None and signal._stopped.wait(5)

    signal = None
    with monkeypatch.context() as patch:
        patch.setattr(routes._ReadResponse, "__call__", call)
        patch.setattr(native, "read", read)
        patch.setattr(reader.policy, "check_plan", active)
        _hidden(
            api.post(url + "/run", json=dict(operation="query", sql=_SELECT)),
            409,
            "snapshot_cancelled",
        )
    _hidden(api.get(url), 410)


@pytest.mark.parametrize("stage", ["reservation", "result"])
def test_disconnect_after_publication_retires_even_a_new_receipt(
    api, document, monkeypatch, stage
):
    url = _reads(document)
    if stage == "result":
        url = _reserve(api, document)
    published = Event()
    cancelled = Event()
    reads = api.app.state.snapshot_reads
    method = "reserve" if stage == "reservation" else "execute"
    publish = getattr(reads, method)
    call = routes._ReadResponse.__call__
    receipt = None

    async def disconnect():
        assert await anyio.to_thread.run_sync(published.wait, 5)
        cancelled.set()
        return {"type": "http.disconnect"}

    async def gone(self, scope, receive, send):
        await call(self, scope, disconnect, send)

    def delayed(*args, **kwargs):
        nonlocal receipt
        receipt = publish(*args, **kwargs)
        published.set()
        assert cancelled.wait(5) and kwargs["budget"].cancel._stopped.wait(5)
        return receipt

    with monkeypatch.context() as patch:
        patch.setattr(reads, method, delayed)
        patch.setattr(routes._ReadResponse, "__call__", gone)
        if stage == "result":
            response = api.post(url + "/run", json=dict(operation="query", sql=_SELECT))
        else:
            response = api.post(
                url,
                json=dict(
                    operation="query", fingerprint=document["workspace"]["fingerprint"]
                ),
            )
        _hidden(response, 409, "snapshot_cancelled")
    _hidden(api.get(_reads(document) + "/" + receipt.read_id), 410)


@pytest.mark.parametrize("frame", ["http.response.start", "http.response.body"])
def test_transport_failure_retires_read_without_disclosing_body(
    api, document, monkeypatch, frame
):
    url = _run(api, document)
    call = routes._ReadResponse.__call__
    reads = api.app.state.snapshot_reads
    release = Mock(wraps=reads.release)

    async def failed(message):
        if message["type"] == frame:
            raise OSError("delivery failed")

    async def lost(self, scope, receive, send):
        await call(self, scope, receive, failed)

    with monkeypatch.context() as patch:
        patch.setattr(routes._ReadResponse, "__call__", lost)
        patch.setattr(reads, "release", release)
        with pytest.raises(OSError, match="delivery failed"):
            api.get(url + "/export.csv")
    release.assert_called_once()
    assert not release.call_args.kwargs["sent"] and not reads._handles
    _hidden(api.get(url), 410)


def test_absolute_ttl_prune_shutdown_and_missing_read(api, document, monkeypatch):
    from schemii.schemii.console import snapshot_reads

    now = monotonic()
    monkeypatch.setattr(snapshot_reads, "monotonic", lambda: now)
    reads = api.app.state.snapshot_reads
    reservation = _reserve(api, document)
    now += 30
    _hidden(
        api.post(reservation + "/run", json=dict(operation="query", sql=_SELECT)), 410
    )
    assert api.delete(reservation).status_code == 204
    url = _run(api, document)
    now += 119
    assert api.get(url).status_code == 200
    now += 1
    reads.prune()
    _hidden(api.get(url + "/export.csv"), 410)
    assert api.delete(url).status_code == 204
    pending = _reserve(api, document)
    result = _run(api, document)
    reads.close()
    assert not reads._handles
    for path in (pending, result):
        _hidden(api.get(path), 409, "snapshot_cancelled")


@pytest.mark.parametrize("stage", ["receipt", "page", "csv"])
def test_serialization_failure_is_private_and_always_retires(
    api, document, monkeypatch, caplog, stage
):
    url = _reserve(api, document) if stage == "receipt" else _run(api, document)
    target, method = {
        "receipt": (routes.Receipt, "model_dump_json"),
        "page": (routes.Page, "model_dump_json"),
        "csv": (routes, "format_csv"),
    }[stage]
    with monkeypatch.context() as patch:
        patch.setattr(target, method, Mock(side_effect=RuntimeError(_PRIVATE)))
        if stage == "receipt":
            response = api.post(url + "/run", json=dict(operation="query", sql=_SELECT))
        else:
            response = api.get(url + ("/export.csv" if stage == "csv" else ""))
        _hidden(response, 503, "snapshot_unavailable")
    assert _PRIVATE not in caplog.text
    _hidden(api.get(url), 410)


def test_denied_export_never_formats_or_replays(api, document, monkeypatch):
    from schemii.common.connections.policy import ConnectionTargetForbiddenError

    url = _run(api, document, table="items")
    access = ProductConnectionAccess.check_operation
    formatter = Mock(side_effect=AssertionError)

    def deny_export(self, actor, profile, operation, **kwargs):
        if operation is Op.CSV_EXPORT:
            raise ConnectionTargetForbiddenError(
                _PRIVATE, code="target_operation_forbidden"
            )
        return access(self, actor, profile, operation, **kwargs)

    monkeypatch.setattr(ProductConnectionAccess, "check_operation", deny_export)
    monkeypatch.setattr(routes, "format_csv", formatter)
    _hidden(api.get(url + "/export.csv"), 403, "snapshot_denied")
    formatter.assert_not_called()
    _hidden(api.get(url), 410)


def test_revocation_during_receipt_encoding_withholds_handle(
    api, document, monkeypatch
):
    url = _reserve(api, document)
    original = routes.Receipt.model_dump_json

    def revoke(*args, **kwargs):
        body = original(*args, **kwargs)
        _revoke(api)
        return body

    monkeypatch.setattr(routes.Receipt, "model_dump_json", revoke)
    _hidden(api.post(url + "/run", json=dict(operation="query", sql=_SELECT)), 404)
    assert not api.app.state.snapshot_reads._handles


def test_disconnect_before_reservation_publication_stops_its_budget(
    api, document, registry, monkeypatch
):
    entered, stopped = Event(), Event()
    call = routes._ReadResponse.__call__

    def delayed(*args, **kwargs):
        budget = kwargs["check"].__self__
        entered.set()
        assert budget.cancel._stopped.wait(5)
        stopped.set()
        budget.check()

    async def disconnect():
        assert await anyio.to_thread.run_sync(entered.wait, 5)
        return {"type": "http.disconnect"}

    async def gone(self, scope, receive, send):
        await call(self, scope, disconnect, send)

    monkeypatch.setattr(registry, "fingerprint", delayed)
    monkeypatch.setattr(routes._ReadResponse, "__call__", gone)
    response = api.post(
        _reads(document),
        json=dict(operation="query", fingerprint=document["workspace"]["fingerprint"]),
    )
    _hidden(response, 409, "snapshot_cancelled")
    assert stopped.is_set() and not api.app.state.snapshot_reads._handles


def test_disconnect_while_sending_stops_delivery_and_retires_result(
    api, document, monkeypatch
):
    url = _run(api, document)
    call = routes._ReadResponse.__call__

    async def gone(self, scope, receive, send):
        started = asyncio.Event()

        async def disconnect():
            await started.wait()
            return {"type": "http.disconnect"}

        async def stalled(message):
            assert message["type"] == "http.response.start"
            started.set()
            await anyio.sleep_forever()

        with anyio.fail_after(2):
            with pytest.raises(asyncio.CancelledError):
                await call(self, scope, disconnect, stalled)
        await routes.Response(status_code=204)(scope, receive, send)

    with monkeypatch.context() as patch:
        patch.setattr(routes._ReadResponse, "__call__", gone)
        assert api.get(url).status_code == 204
    _hidden(api.get(url), 410)


def test_lifespan_prunes_and_closes_only_its_own_read_registry(
    api, document, monkeypatch
):
    from schemii import main

    reads = api.app.state.snapshot_reads
    assert reads is not main.app.state.snapshot_reads
    _reserve(api, document)
    swept = Event()
    original = reads.prune

    def prune():
        original()
        swept.set()

    monkeypatch.setattr(reads, "prune", prune)
    monkeypatch.setattr(main, "CHAT_MAINTENANCE_SECONDS", 0.01)

    async def scenario():
        async with api.app.router.lifespan_context(api.app):
            assert await asyncio.to_thread(swept.wait, 2)
            assert reads._handles and not reads._closed
        assert not reads._handles and reads._closed

    asyncio.run(scenario())


def test_repeated_request_cancellation_joins_the_active_native_worker(
    api, document, monkeypatch
):
    url = _reserve(api, document)
    running, interrupted, release, closed = Event(), Event(), Event(), Event()
    call = routes._ReadResponse.__call__
    native = api.app.state.services.connections._snapshot_reader
    execute = native.read
    signal = None

    def read(*args, **kwargs):
        nonlocal signal
        signal = kwargs["cancel"]
        try:
            return execute(*args, **kwargs)
        finally:
            closed.set()

    def active(*args):
        running.set()
        assert signal._stopped.wait(5)
        interrupted.set()
        assert release.wait(5)

    async def stopped(self, scope, receive, send):
        task = asyncio.create_task(call(self, scope, receive, send))
        try:
            assert await asyncio.to_thread(running.wait, 5)
            task.cancel()
            assert await asyncio.to_thread(interrupted.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and not closed.is_set()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set() and signal._connection is None
        assert not reader._actors and not reader._resources
        await routes.Response(status_code=204)(scope, receive, send)

    with monkeypatch.context() as patch:
        patch.setattr(routes._ReadResponse, "__call__", stopped)
        patch.setattr(native, "read", read)
        patch.setattr(reader.policy, "check_plan", active)
        assert (
            api.post(
                url + "/run", json=dict(operation="query", sql=_SELECT)
            ).status_code
            == 204
        )
    _hidden(api.get(url), 410)
