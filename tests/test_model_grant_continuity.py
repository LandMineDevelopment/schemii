"""Inspection and creation must agree on the author's readable source."""

from contextlib import contextmanager, nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.service import AuthService
from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.metadata.models import LOCAL_PROTOTYPE_USER_ID as OWNER
from schemii.common.postgres.models import PostgresColumn
from schemii.main import create_app, create_services
from schemii.schemoo import ai_tools, routes
from schemii.schemoo.store import ModelNotFoundError, PostgresModelRepository


@pytest.fixture
def managed():
    services = replace(create_services(), postgres=Mock())
    profile = services.connections.create_schemii_owned(
        PostgresConnectionCreate(
            name="People",
            host="localhost",
            database="warehouse",
            username="reader",
            password="unused",
        )
    )
    app = create_app(services)
    auth = AuthService(enabled=True, setup_token="unused")
    services.connections.set_authority(auth)
    with auth.store.transaction(write=True) as state:
        state["users"][OWNER] = dict(
            id=OWNER,
            username=OWNER,
            display_name="Author",
            disabled=False,
            is_admin=False,
        )
        state["roles"]["author"] = dict(
            id="author",
            user_ids=[OWNER],
            capabilities=["schemoo:access"],
            connections=[
                dict(
                    owner_id=profile.owner_id,
                    connection_id=profile.id,
                    allow_authoring=True,
                )
            ],
        )
    columns = [
        PostgresColumn(name=name, ordinal=i, data_type="integer", nullable=False)
        for i, name in enumerate(("id", "manager", "age"), 1)
    ]
    table = SimpleNamespace(name="people", columns=columns)
    relationship = SimpleNamespace(
        name="manager_fk",
        source_namespace="public",
        source_table="people",
        source_columns=["manager"],
        target_namespace="public",
        target_table="people",
        target_columns=["id"],
    )
    live = SimpleNamespace(
        tables=[table], relationships=[relationship], fingerprint="native"
    )
    readable = {("people", "id"), ("people", "manager")}
    services.postgres.introspect_readable.return_value = live, readable
    with TestClient(app, base_url="http://localhost") as api:
        yield api, profile.id, readable


@pytest.mark.parametrize("change", ["grant", "revoke"])
def test_grant_only_drift_requires_reinspection_before_model_creation(managed, change):
    api, connection_id, readable = managed
    params = {"connection_id": connection_id, "namespace": "public"}
    catalog = api.get("/api/v1/schemoo/catalog", params=params).json()
    assert catalog["fingerprint"] == "native" and len(catalog["relationships"]) == 1
    body = {
        "name": "People",
        "connectionId": connection_id,
        "namespace": "public",
        "sourceToken": catalog["sourceToken"],
        "catalogFingerprint": catalog["fingerprint"],
    }
    if change == "grant":
        readable.add(("people", "age"))
    else:
        readable.remove(("people", "manager"))
    denied = api.post("/api/v1/schemoo/models", json=body)
    assert denied.status_code == 409
    assert denied.json()["error"]["code"] == "model_source_changed"
    assert not api.app.state.services.models.list(OWNER)

    current = api.get("/api/v1/schemoo/catalog", params=params).json()
    assert current["sourceToken"] != catalog["sourceToken"]
    assert current["fingerprint"] == catalog["fingerprint"]
    saved = api.post(
        "/api/v1/schemoo/models", json={**body, "sourceToken": current["sourceToken"]}
    )
    assert saved.status_code == 201
    assert saved.json()["catalogFingerprint"] == "native"
    contract = saved.json()["definition"]["sourceContract"]
    assert contract["relationships"] == current["relationships"]
    assert {column["name"] for column in contract["tables"][0]["columns"]} == {
        name for _, name in readable
    }


def test_assistant_cannot_save_an_old_readable_projection(managed):
    api, connection_id, readable = managed
    services = api.app.state.services
    args = {"connectionId": connection_id, "namespace": "public"}
    catalog = ai_tools.execute_action(
        services, OWNER, None, {"operation": "catalog", "args": args}
    )
    action = ai_tools.validate_action(
        {
            "operation": "create_model",
            "args": {
                **args,
                "name": "People",
                "sourceToken": catalog["sourceToken"],
                "catalogFingerprint": catalog["fingerprint"],
            },
        }
    )
    readable.remove(("people", "manager"))
    with pytest.raises(ApiProblem) as denied:
        ai_tools.execute_action(services, OWNER, None, action)
    assert denied.value.code == "model_source_changed"
    assert not services.models.list(OWNER)


@pytest.mark.parametrize("mode", ["managed", "private", "offline"])
def test_post_lock_grant_check_uses_the_creation_transaction(
    managed, mode, monkeypatch
):
    api, connection_id, _ = managed
    services = api.app.state.services
    if mode == "offline":
        services.connections.set_authority(AuthService(enabled=False))
    if mode != "managed":
        connection_id = services.connections.create(
            OWNER,
            PostgresConnectionCreate(
                name="Private",
                database="warehouse",
                host="localhost",
                username="reader",
            ),
        ).id
        services.postgres.introspect.return_value = (
            services.postgres.introspect_readable.return_value[0]
        )
    scoped = routes.authoring_services(services)
    access = scoped.connections
    profile = access.get(OWNER, connection_id)
    row = profile.model_dump()
    row["database_name"] = row.pop("database")
    cursor = Mock()
    events = []

    def execute(sql, parameters):
        if "metadata.postgres_connections" in sql:
            assert "FOR UPDATE" in sql
            events.append("profile")
            cursor.fetchone.return_value = row
        elif "metadata.users" in sql:
            assert "FOR UPDATE" in sql and parameters == (OWNER,)
            events.append("owner")
            cursor.fetchone.return_value = {"id": OWNER}
        elif "metadata.auth_accounts" in sql:
            # Access was present before the lock wait and is gone on return.
            events.append("rechecked")
            assert "FOR SHARE" in sql and OWNER in parameters
            if mode == "managed":
                assert connection_id in parameters and "schemoo:access" in parameters
            cursor.fetchone.return_value = None
            cursor.fetchall.return_value = []
        elif "count(*)" in sql:
            events.append("quota")
            cursor.fetchone.return_value = {"count": 0}

    cursor.execute.side_effect = execute

    @contextmanager
    def acquire():
        events.append("acquired")
        # A nested profile read would need a second metadata connection.
        monkeypatch.setattr(access, "get", lambda *_: pytest.fail("nested checkout"))
        yield SimpleNamespace(cursor=lambda: nullcontext(cursor))

    scoped.models = PostgresModelRepository(acquire)
    insert = Mock()
    monkeypatch.setattr(scoped.models, "_insert_model", insert)
    body = routes.CreateRequest(
        name="People", connection_id=connection_id, namespace="public"
    )
    if mode == "offline":
        routes.create_model_from_source(scoped, OWNER, body)
        insert.assert_called_once()
        assert events == ["acquired", "profile", "owner", "quota"]
    else:
        with pytest.raises(ModelNotFoundError):
            routes.create_model_from_source(scoped, OWNER, body)
        insert.assert_not_called()
        assert events == ["acquired", "profile", "owner", "rechecked"]


@pytest.mark.parametrize("change", ["grant", "revision", "assistant", "none"])
def test_assistant_save_checks_locked_model_and_profile_on_writer_cursor(
    managed, monkeypatch, change
):
    from schemii.common.connections.operations import TargetOperation
    from schemii.common.postgres.adapter import PostgresAdapter

    api, connection_id, _ = managed
    services = api.app.state.services
    rules = {
        "root": "people",
        "nodes": [{"id": "people", "table": "people", "label": "People"}],
    }
    created = ai_tools.execute_action(
        services,
        OWNER,
        None,
        {
            "operation": "create_model",
            "args": {
                "name": "Original",
                "namespace": "public",
                "connectionId": connection_id,
                "definition": rules,
            },
        },
    )
    model = services.models.get(OWNER, created["id"])
    profile = services.connections.for_product("schemoo").get(OWNER, connection_id)
    row = profile.model_dump()
    row["database_name"] = row.pop("database")
    events = []
    cursor = Mock()

    def execute(sql, params):
        if "metadata.postgres_connections" in sql:
            assert "FOR UPDATE" in sql and params == (profile.owner_id, profile.id)
            events.append("profile")
            cursor.fetchone.return_value = {
                **row,
                "revision": profile.revision + (change == "revision"),
            }
        elif sql.startswith("SELECT * FROM schemoo.models"):
            assert "FOR UPDATE" in sql and params == (OWNER, model.id)
            events.append("model")
            if change == "assistant":
                monkeypatch.setattr(
                    PostgresAdapter,
                    "operations",
                    PostgresAdapter.operations - {TargetOperation.AI_READ},
                )
            cursor.fetchone.return_value = model.model_dump()
        elif "metadata.auth_accounts" in sql:
            assert "FOR SHARE" in sql and OWNER in params
            assert profile.id in params and "schemoo:access" in params
            events.append("grant")
            cursor.fetchone.return_value = None if change == "grant" else {"one": 1}
        else:
            assert sql.startswith("UPDATE schemoo.models")
            events.append("write")
            cursor.fetchone.return_value = {
                **model.model_dump(),
                "revision": 2,
                "name": "Edited",
            }

    cursor.execute.side_effect = execute

    @contextmanager
    def writer():
        events.append("checkout")
        monkeypatch.setattr(
            services.connections, "get", lambda *_: pytest.fail("nested checkout")
        )
        yield SimpleNamespace(cursor=lambda: nullcontext(cursor))

    monkeypatch.setattr(
        services.models, "update", PostgresModelRepository(writer).update
    )
    action = {
        "operation": "patch_model",
        "args": {"expectedRevision": 1, "name": "Edited"},
    }
    if change == "none":
        result = ai_tools.execute_action(services, OWNER, model.id, action)
        assert result["revision"] == 2 and result["catalogFingerprint"] == "native"
    else:
        with pytest.raises(ApiProblem) as denied:
            ai_tools.execute_action(services, OWNER, model.id, action)
        assert (
            denied.value.code
            == {
                "grant": "model_source_not_found",
                "assistant": "target_operation_unsupported",
                "revision": "model_source_changed",
            }[change]
        )
    assert events == ["checkout", "profile", "model", "grant"] + (
        ["write"] if change == "none" else []
    )
    services.postgres.introspect.assert_not_called()
