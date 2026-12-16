"""Exercise the installed ASGI routes with a disconnect while the worker runs."""

import asyncio
from contextlib import contextmanager
from threading import Event
from time import monotonic
from unittest.mock import Mock

import pytest

from schemii.common.sqlite import reader
from schemii.common.sqlite.adapter import SQLiteAdapter
from tests.test_api import create_connection
from tests.test_snapshot_api import (
    _ACCOUNTS,
    _ADMIN,
    _AVAILABLE,
    _CAPS,
    _CONNECTIONS,
    _GRANTED,
    _MANAGED,
    _PG,
    _REFERENCE,
    _audit,
    _client,
    _delete,
    _grant,
    admin as admin,
    profile as profile,
    registry as registry,
    root as root,
)


@contextmanager
def _disconnect(admin, monkeypatch):
    ready = Event()
    stopped = Event()
    cancel = reader.ReadCancellation.cancel

    async def disconnect_after_body(scope, receive, send):
        consumed = False

        async def incoming():
            nonlocal consumed
            if not consumed:
                message = await receive()
                consumed = not message.get("more_body", False)
                return message
            assert await asyncio.to_thread(ready.wait, 2)
            return {"type": "http.disconnect"}

        await admin.app(scope, incoming, send)

    def observe(token):
        cancel(token)
        stopped.set()

    def pause():
        ready.set()
        assert stopped.wait(2)

    with monkeypatch.context() as patch:
        patch.setattr(reader.ReadCancellation, "cancel", observe)
        api = _client(disconnect_after_body)
        api.cookies.update(admin.cookies)
        yield api, patch, pause
        assert ready.is_set() and stopped.is_set()
    assert not reader._actors and not reader._resources


def _cancelled(response):
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "snapshot_cancelled"
    assert "Café A" not in response.text


def test_disconnect_during_registration_does_not_publish(admin, registry, monkeypatch):
    validate = registry.validate
    with _disconnect(admin, monkeypatch) as (api, patch, pause):

        def validating(*args, **kwargs):
            info = validate(*args, **kwargs)
            assert reader._resources
            pause()
            return info

        patch.setattr(registry, "validate", validating)
        _cancelled(api.post(_ADMIN, json=_REFERENCE))
    assert admin.get(_ADMIN).json()["snapshots"] == []
    assert not _audit(admin)
    assert admin.post(_ADMIN, json=_REFERENCE).status_code == 201


def test_disconnect_at_delete_writer_preserves_profile(admin, profile, monkeypatch):
    store = admin.app.state.services.connections._repository
    delete = store.delete_snapshot
    with _disconnect(admin, monkeypatch) as (api, patch, pause):

        def deleting(*args, **kwargs):
            pause()
            return delete(*args, **kwargs)

        patch.setattr(store, "delete_snapshot", deleting)
        _cancelled(_delete(api, profile))
    assert admin.get(_ADMIN).json()["snapshots"] == [profile]
    assert len(_audit(admin)) == 1
    assert _delete(admin, profile).status_code == 204


@pytest.mark.parametrize("disconnect", [True, False])
def test_inventory_observes_request_budget_during_registry_wait(
    admin, registry, monkeypatch, disconnect
):
    now = monotonic()
    deadline = now + reader._LIFETIME_SECONDS
    service = admin.app.state.services.connections
    inventory = service.list_available_snapshots
    lock = registry._lock
    observed = Mock(wraps=lock)

    def before_service(*args, **options):
        nonlocal now
        # Spend part of the HTTP budget before the service creates its view.
        assert options["deadline"] == deadline
        now += 1
        return inventory(*args, **options)

    def wait(**kwargs):
        nonlocal now
        assert not lock.acquire(**kwargs)
        if disconnect:
            pause()
        else:
            now = deadline
        return False

    observed.acquire.side_effect = wait
    with monkeypatch.context() as patch, lock:
        patch.setattr(reader, "monotonic", lambda: now)
        patch.setattr(service, "list_available_snapshots", before_service)
        patch.setattr(registry, "_lock", observed)
        if disconnect:
            with _disconnect(admin, patch) as (api, _, pause):
                _cancelled(api.get(_AVAILABLE))
        else:
            result = admin.get(_AVAILABLE)
            assert result.status_code == 504
            assert result.json()["error"]["code"] == "snapshot_timeout"
        observed.acquire.assert_called_once()
    assert admin.get(_AVAILABLE).status_code == 200


@pytest.mark.parametrize(
    "route", ["admin", "probe", "namespaces", "managed", "granted"]
)
def test_disconnect_withholds_discovery_results(admin, profile, route, monkeypatch):
    actor = admin.get("/api/v1/auth/me").json()["user"]["id"]
    access = dict(capabilities=_CAPS, connections=[_grant(profile)])
    assert (
        admin.patch(f"{_ACCOUNTS}/{actor}", json={"direct_access": access}).status_code
        == 200
    )
    base = _MANAGED if route == "admin" else _CONNECTIONS
    target = f"{base}/{profile['id']}"
    if route in ("managed", "granted"):
        method, url = "GET", _ADMIN if route == "managed" else _GRANTED
        owner, name = admin.app.state.services.connections._repository, "list_snapshots"
    elif route == "namespaces":
        method, url = "GET", target + "/namespaces"
        owner, name = SQLiteAdapter, "list_namespaces"
    else:
        method, url = "POST", target + "/test"
        owner, name = SQLiteAdapter, "test_connection"
    operation = getattr(owner, name)
    with _disconnect(admin, monkeypatch) as (api, patch, pause):

        def delayed(*args, **kwargs):
            result = operation(*args, **kwargs)
            pause()
            return result

        patch.setattr(owner, name, delayed)
        _cancelled(api.request(method, url))
    assert admin.request(method, url).status_code == 200


def test_postgres_probes_never_start_snapshot_work(admin, monkeypatch):
    personal = create_connection(admin)
    managed = admin.post(_MANAGED, json=_PG).json()
    monkeypatch.setattr(reader.ReadBudget, "start", Mock(side_effect=AssertionError))
    for base, saved in ((_CONNECTIONS, personal), (_MANAGED, managed)):
        assert admin.post(f"{base}/{saved['id']}/test").status_code == 200
    assert admin.get(f"{_CONNECTIONS}/{personal['id']}/namespaces").status_code == 200
